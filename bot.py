"""KXBTC15M evening strategy. Default: Kalshi demo, no real funds.
Run one process and use a dedicated account/subaccount. See README.
"""
from __future__ import annotations
import argparse, base64, hashlib, json, logging, os, signal, time, uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa, padding
from filelock import FileLock

ET = ZoneInfo('America/New_York')
UTC = timezone.utc
D = Decimal
SERIES = 'KXBTC15M'
ROOTS = {'demo':'https://external-api.demo.kalshi.co', 'live':'https://external-api.kalshi.com'}
PREFIX = '/trade-api/v2'
TERMINAL = {'executed', 'canceled', 'cancelled'}
log = logging.getLogger('evening')

def timestamp(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(UTC)

def now_utc():
    return datetime.now(UTC)

def day_key(dt):
    return dt.astimezone(ET).date().isoformat()

def in_window(dt):
    return 17 <= dt.astimezone(ET).hour < 22

def market_slot(m):
    close = timestamp(m['close_time'])
    return close - timedelta(minutes=15), close

def eligible(m, now, lag):
    if not m['ticker'].startswith(SERIES+'-') or m.get('status') not in {'active','open'}:
        return False
    start, close = market_slot(m)
    local = start.astimezone(ET)
    return (in_window(start) and in_window(now) and local.minute % 15 == 0
            and local.second == 0 and local.microsecond == 0
            and close.astimezone(ET).date() == local.date()
            and timestamp(m['open_time']) <= now
            and start <= now < close and (now-start).total_seconds() <= lag)

def order_body(ticker, side, qty, close, cid, subaccount, exchange_index=0):
    # V2 quotes the YES book: selling YES at .99 is buying NO at .01.
    return dict(ticker=ticker, side='bid' if side=='yes' else 'ask',
                price='0.0100' if side=='yes' else '0.9900', count=f'{qty}.00',
                client_order_id=cid, time_in_force='good_till_canceled',
                expiration_time=int(close.timestamp()), post_only=True,
                cancel_order_on_pause=True, self_trade_prevention_type='taker_at_cross',
                subaccount=subaccount, exchange_index=exchange_index)

class APIError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(f'HTTP {code}: {message}')
        self.code=code

class Kalshi:
    def __init__(self, mode, key_id, key_file, subaccount=0):
        self.root=ROOTS[mode]; self.key_id=key_id; self.subaccount=subaccount
        self.key=serialization.load_pem_private_key(Path(key_file).read_bytes(), password=None)
        self.session=requests.Session()
    def request(self, method, path, params=None, body=None, auth=True):
        full=PREFIX+path
        headers={'Accept':'application/json'}
        if auth:
            ts=str(time.time_ns()//1_000_000); msg=(ts+method+full).encode()
            if isinstance(self.key, ed25519.Ed25519PrivateKey): sig=self.key.sign(msg)
            elif isinstance(self.key, rsa.RSAPrivateKey):
                sig=self.key.sign(msg,padding.PSS(mgf=padding.MGF1(hashes.SHA256()),salt_length=32),hashes.SHA256())
            else: raise ValueError('Unsupported private key type')
            headers.update({'KALSHI-ACCESS-KEY':self.key_id,'KALSHI-ACCESS-TIMESTAMP':ts,
                            'KALSHI-ACCESS-SIGNATURE':base64.b64encode(sig).decode()})
        # Never automatically retry a write whose outcome is ambiguous.
        resp=self.session.request(method,self.root+full,params=params,json=body,headers=headers,timeout=(3,6),allow_redirects=False)
        if not 200<=resp.status_code<300:
            raise APIError(resp.status_code,resp.text[:350])
        return resp.json()
    def pages(self,path,key,params,auth=True):
        p=dict(params); seen=set()
        while True:
            obj=self.request('GET',path,params=p,auth=auth)
            yield from obj[key]
            c=obj.get('cursor')
            if not c: return
            if c in seen: raise RuntimeError('Repeated cursor')
            seen.add(c); p['cursor']=c
    def markets(self,now):
        return list(self.pages('/markets','markets',dict(series_ticker=SERIES,
            min_close_ts=int(now.timestamp())-1,max_close_ts=int(now.timestamp())+901,limit=100),auth=False))
    def market(self,ticker):
        return self.request('GET','/markets/'+ticker,auth=False)['market']
    def create(self,body): return self.request('POST','/portfolio/events/orders',body=body)
    def orders(self,ticker):
        return list(self.pages('/portfolio/orders','orders',dict(ticker=ticker,limit=100,subaccount=self.subaccount)))
    def cancel(self,ticker,oid):
        return self.request('DELETE','/portfolio/events/orders/'+oid,params=dict(market_ticker=ticker,subaccount=self.subaccount))

class State:
    def __init__(self,path,identity):
        self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True)
        if self.path.exists():
            self.data=json.loads(self.path.read_text())
            if self.data['identity']!=identity: raise RuntimeError('State belongs to a different mode/account/configuration')
        else:
            self.data={'identity':identity,'markets':{},'won_days':[],'halt_days':[]}
            self.save()
    def save(self):
        tmp=self.path.with_suffix('.tmp')
        with tmp.open('w') as f:
            json.dump(self.data,f,indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,self.path)
    def halt(self,day):
        if day not in self.data['halt_days']: self.data['halt_days'].append(day); self.save()
    def won(self,day):
        if day not in self.data['won_days']: self.data['won_days'].append(day); self.save()
    def blocked(self,day): return day in self.data['won_days'] or day in self.data['halt_days']
    def pending(self): return [r for r in self.data['markets'].values() if not r.get('done')]

class Bot:
    def __init__(self,api,state,qty=100,lag=60,max_daily=40):
        self.api=api; self.state=state; self.qty=qty; self.lag=lag; self.cap=D(str(max_daily)); self.stopping=False
    def reserve_used(self,day):
        # Count worst-case original order budgets, regardless of later fills; conservative.
        return sum((D(r['qty'])*D('.02') for r in self.state.data['markets'].values() if r['day']==day),D(0))
    def enter(self,m):
        ticker=m['ticker']; start,close=market_slot(m); day=day_key(start)
        r={'ticker':ticker,'day':day,'close':close.isoformat(),'qty':self.qty,'orders':{},'done':False,'stop':False}
        self.state.data['markets'][ticker]=r; self.state.save()
        for side in ('yes','no'):
            if self.stopping or not eligible(m,now_utc(),self.lag): break
            cid='btc15-'+uuid.uuid4().hex
            o={'cid':cid,'id':None,'submitted':True,'terminal':False,'filled':'0','fees':'0'}
            r['orders'][side]=o; self.state.save()  # write intent BEFORE calling exchange
            try:
                response=self.api.create(order_body(ticker,side,self.qty,close,cid,self.api.subaccount,m.get("exchange_index",0)))
                o['id']=response['order_id']; o['filled']=response['fill_count']
                self.state.save()
                log.info('Submitted %s %s %s contracts at 1 cent; initial filled=%s',ticker,side,self.qty,o['filled'])
                if D(o['filled'])>0: break # first side already filled; don't post opposite
            except Exception:
                r['stop']=True; self.state.halt(day); self.state.save()
                log.exception('Order submission uncertain/rejected; no retries; attempting reconciliation')
                break
    def sync(self,r):
        if not r['orders']: return
        rows=self.api.orders(r['ticker']); bycid={}
        for row in rows:
            cid=row.get('client_order_id')
            if cid in bycid and bycid[cid]['order_id']!=row['order_id']: raise RuntimeError('Duplicate client order ID')
            bycid[cid]=row
        for side,o in r['orders'].items():
            row=bycid.get(o['cid'])
            if row is None: continue # asynchronous reads: unresolved intent blocks further entries
            if o['id'] and o['id']!=row['order_id']: raise RuntimeError('Order ID mismatch')
            if row['ticker']!=r['ticker'] or D(row['initial_count_fp'])!=D(r['qty']): raise RuntimeError('Order metadata mismatch')
            if row.get('book_side') not in (None,'bid' if side=='yes' else 'ask'): raise RuntimeError('Book side mismatch')
            if D(row['yes_price_dollars'])!=D('.01' if side=='yes' else '.99'): raise RuntimeError('Order price mismatch')
            o['id']=row['order_id']
            filled=D(row['fill_count_fp'])
            if not D(0)<=filled<=D(r['qty']): raise RuntimeError('Invalid fill quantity')
            if filled<D(o['filled']): continue # stale replica read; never regress
            o['filled']=str(filled)
            o['fees']=str(D(row['maker_fees_dollars'])+D(row['taker_fees_dollars']))
            o['cost']=str(D(row['maker_fill_cost_dollars'])+D(row['taker_fill_cost_dollars']))
            # cost fields may use YES-leg conventions; use conservative limit cost in P&L below
            if row['status'] in TERMINAL:
                o['terminal']=True
            elif row['status'] not in {'resting','pending'}: raise RuntimeError('Unexpected order status '+row['status'])
        self.state.save()
    def cancel(self,r,side,o):
        if o['terminal'] or not o['id']: return
        # Rate-limit repeated cancels during eventual consistency; no assumption that 404 means canceled.
        if time.time()-o.get('last_cancel',0)<3: return
        o['last_cancel']=time.time(); self.state.save()
        try:
            self.api.cancel(r['ticker'],o['id']); log.info('Cancel requested: %s %s',r['ticker'],side)
        except APIError as e:
            if e.code!=404: raise
            log.warning('Cancel returned 404; still waiting for terminal order confirmation')
    def manage(self,r,now):
        try:
            self.sync(r)
        except Exception:
            r['stop']=True; self.state.halt(r['day']); self.state.save()
            for side,o in r['orders'].items():
                try: self.cancel(r,side,o)
                except Exception: log.exception('Emergency cancellation failed')
            raise
        orders=r['orders']; close=timestamp(r['close'])
        force=self.stopping or r['stop'] or now>=close or not in_window(now) or self.state.blocked(r['day'])
        filled={s for s,o in orders.items() if D(o['filled'])>0}
        if len(filled)>1: # both sides filled before cancellation; cancel all remaining exposure
            r['stop']=True; self.state.halt(r['day']); force=True
        for side,o in orders.items():
            if force or (filled and side not in filled): self.cancel(r,side,o)
        if not all(o['terminal'] for o in orders.values()): return
        if not filled:
            r['done']=True; self.state.save(); return
        if now<close: return
        market=self.api.market(r['ticker']); result=market.get('result')
        if market.get('status') not in {'settled','finalized'}: return
        if result not in {'yes','no'}:
            self.state.halt(r['day']); raise RuntimeError('Nonbinary settlement; manual reconciliation required')
        total=sum((D(o['filled']) for o in orders.values()),D(0))
        won=D(orders.get(result,{}).get('filled','0'))
        fees=sum((D(o['fees']) for o in orders.values()),D(0))
        pnl=won-total*D('.01')-fees
        r.update(done=True,result=result,winning_contracts=str(won),pnl_limit_price=str(pnl))
        if won>0: self.state.won(r['day'])  # any positive winning fill triggers the daily lock
        self.state.save()
        log.info('Settled %s: %s winning contracts; P&L at limit price %s; day locked=%s',r['ticker'],won,pnl,self.state.blocked(r['day']))
    def step(self,now):
        for r in self.state.pending(): self.manage(r,now)
        if self.stopping or self.state.pending() or not in_window(now) or self.state.blocked(day_key(now)): return
        # Never open another position while prior orders/settlement are unresolved.
        if self.reserve_used(day_key(now))+D(self.qty)*D('.02')>self.cap: return
        candidates=[m for m in self.api.markets(now) if eligible(m,now,self.lag)]
        if len(candidates)>1: raise RuntimeError('Multiple eligible series markets; refusing to guess')
        if not candidates: return
        m=candidates[0]
        if m['ticker'] not in self.state.data['markets']:
            if any(str(o.get('client_order_id','')).startswith('btc15-') for o in self.api.orders(m['ticker'])):
                raise RuntimeError('Existing bot-tagged orders without local state; restore the original state file')
            # Refresh single market after cached listing; recompute clock.
            current=self.api.market(m['ticker']); clock=now_utc()
            if eligible(current,clock,self.lag): self.enter(current)
    def shutdown(self):
        self.stopping=True
        # Best effort; server-side expiration remains in force if connectivity fails.
        for r in self.state.pending():
            try:
                self.sync(r)
                for s,o in r['orders'].items(): self.cancel(r,s,o)
            except Exception: log.exception('Shutdown reconciliation failed; check exchange orders manually')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode',choices=['demo','live'],default='demo')
    p.add_argument('--confirm-live',action='store_true',help='Explicit acknowledgement of real-money execution')
    p.add_argument('--qty',type=int,default=100)
    p.add_argument('--max-daily-reserve',type=Decimal,default=D('40'),help='Cap on original two-sided order budget, before any fees')
    p.add_argument('--entry-lag',type=int,default=60,help='Skip market if more than this many seconds past slot start')
    p.add_argument('--poll',type=float,default=2.0)
    p.add_argument('--state',type=Path)
    p.add_argument('--subaccount',type=int,default=0)
    args=p.parse_args()
    if args.mode=='live' and not args.confirm_live: p.error('Live trading requires --confirm-live')
    if not 1<=args.qty<=100 or not 0<args.max_daily_reserve<=D('40') or not 1<=args.entry_lag<=120 or not 1<=args.poll<=30 or not 0<=args.subaccount<=63: p.error('Invalid quantity, budget, entry lag, polling, or subaccount')
    if args.max_daily_reserve < D(args.qty)*D('.02'): p.error('Daily reserve must cover both sides')
    key=os.getenv('KALSHI_KEY_ID'); pem=os.getenv('KALSHI_PRIVATE_KEY_PATH')
    if not key or not pem: p.error('Set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH (demo credentials for demo mode)')
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    path=args.state or Path(f'state/{args.mode}.json'); path.parent.mkdir(parents=True,exist_ok=True)
    identity={'mode':args.mode,'account_hash':hashlib.sha256(key.encode()).hexdigest(),'subaccount':args.subaccount,'qty':args.qty}
    with FileLock(str(path)+'.lock',timeout=0):
        api=Kalshi(args.mode,key,pem,args.subaccount); state=State(path,identity)
        bot=Bot(api,state,args.qty,args.entry_lag,args.max_daily_reserve)
        def stop(*_): bot.stopping=True
        signal.signal(signal.SIGINT,stop); signal.signal(signal.SIGTERM,stop)
        log.info('Starting %s: %s contracts per side, 5–10 PM ET, reserve cap $%s',args.mode,args.qty,args.max_daily_reserve)
        try:
            while not bot.stopping:
                try: bot.step(now_utc())
                except Exception:
                    # Fail closed for the current evening; continue reconciliation.
                    state.halt(day_key(now_utc())); log.exception('Session halted; reconciling existing orders only')
                time.sleep(args.poll if state.pending() or in_window(now_utc()) else 15)
        finally: bot.shutdown()

if __name__=='__main__': main()

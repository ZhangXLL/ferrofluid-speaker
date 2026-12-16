"""I4 data-only Open-Meteo seam. No sockets, IP location, keys or live CLI."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, date
import copy
import json
import math
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .agent_adapter import AgentError


def fail(code):raise AgentError(code,'weather')


def zone(value):
    try:return ZoneInfo(value)
    except ZoneInfoNotFoundError:fail('weather_timezone_data_missing_or_invalid')
    except (TypeError,ValueError):fail('weather_timezone_invalid')


def moment(value):
    try:
        result=datetime.fromisoformat(value)
        if result.tzinfo is None:raise ValueError()
        return result
    except (TypeError,ValueError):fail('weather_timestamp_invalid')


@dataclass(frozen=True)
class Location:
    id: str
    label: str
    latitude: float
    longitude: float
    timezone: str
    aliases: tuple=()

    def __post_init__(self):
        from .agent_adapter import bounded_id
        bounded_id(self.id)
        if not isinstance(self.label,str) or not 1<=len(self.label)<=96:fail('weather_location_invalid')
        for n,low,high in ((self.latitude,-90,90),(self.longitude,-180,180)):
            if type(n) not in (int,float) or not math.isfinite(n) or not low<=n<=high:fail('weather_location_invalid')
        if not isinstance(self.aliases,tuple) or any(not isinstance(a,str) or not 1<=len(a)<=96 for a in self.aliases):fail('weather_location_invalid')
        zone(self.timezone)

    def public(self):return dict(id=self.id,label=self.label,timezone=self.timezone)


@dataclass(frozen=True)
class WeatherConfig:
    timezone: str='Asia/Shanghai'
    default_location: str|None=None
    locations: tuple=()
    provider: str='open_meteo'
    enabled: bool=False
    max_external_requests: int=2
    timeout_seconds: int=5
    response_bytes: int=65536
    current_ttl_seconds: int=600
    forecast_ttl_seconds: int=1800

    def __post_init__(self):
        zone(self.timezone)
        if self.provider!='open_meteo' or type(self.enabled) is not bool:fail('weather_config_invalid')
        for key,bounds in {'max_external_requests':(1,2),'timeout_seconds':(1,5),'response_bytes':(1024,65536),
                           'current_ttl_seconds':(1,600),'forecast_ttl_seconds':(1,1800)}.items():
            if type(getattr(self,key)) is not int or not bounds[0]<=getattr(self,key)<=bounds[1]:fail('weather_config_invalid')
        if not isinstance(self.locations,tuple) or any(not isinstance(x,Location) for x in self.locations):fail('weather_config_invalid')
        ids=[x.id for x in self.locations]
        if len(ids)!=len(set(ids)) or len(ids)>64 or self.default_location is not None and self.default_location not in ids:fail('weather_config_invalid')

    @classmethod
    def load(cls,path):
        try:
            raw=json.loads(__import__('pathlib').Path(path).read_text(encoding='utf-8'))
            if not isinstance(raw,dict) or set(raw)!=set(cls.__dataclass_fields__):fail('weather_config_invalid')
            raw['locations']=tuple(Location(**dict(x,aliases=tuple(x.get('aliases',())))) for x in raw['locations'])
            return cls(**raw)
        except (OSError,ValueError,TypeError,KeyError):fail('weather_config_invalid')


def query_date(value,now,tz):
    if not isinstance(now,datetime) or now.tzinfo is None:fail('weather_clock_invalid')
    today=now.astimezone(zone(tz)).date()
    if value in ('今天','明天','后天'):
        result=today+timedelta(days=('今天','明天','后天').index(value))
    else:
        try:
            if not isinstance(value,str) or len(value)!=10:raise ValueError()
            result=date.fromisoformat(value)
        except (TypeError,ValueError):fail('weather_date_clarify')
    if not today<=result<=today+timedelta(days=2):fail('weather_date_out_of_candidate_range')
    return result.isoformat()


class OpenMeteoTransport:
    """Explicit injected HTTP executor. No default executor or real requests."""
    def __init__(self,request):self.request=request

    def __call__(self,route,params,timeout,limit):
        origins={'geocode':'https://geocoding-api.open-meteo.com/v1/search',
                 'forecast':'https://api.open-meteo.com/v1/forecast'}
        if route not in origins:fail('weather_route_invalid')
        # request owns HTTPS/no redirect/no retries and its cancellation proof.
        return self.request(origins[route]+'?'+urlencode(params),timeout=timeout,max_bytes=limit)


class WeatherService:
    def __init__(self,config,fetch=None,*,now=lambda:datetime.now(timezone.utc)):
        self.config,self.fetch,self.now=config,fetch,now
        import threading
        self.cache={};self.requests={};self.failed_runs=set();self.lock=threading.RLock()

    def _fetch(self,route,params,control):
        control.check()
        if not self.config.enabled or self.fetch is None:fail('weather_live_not_enabled')
        if control.deadline-control.clock()<=0:fail('weather_deadline')
        with self.lock:
            if control.id in self.failed_runs:fail('weather_attempt_failed_no_retry')
            n=self.requests.get(control.id,0)
            if n>=self.config.max_external_requests:fail('weather_external_budget_exceeded')
            if control.id not in self.requests and len(self.requests)>=128:fail('weather_run_capacity')
            self.requests[control.id]=n+1  # Reserve before physical dispatch; never refund.
        try:
            value=self.fetch(route,params,min(self.config.timeout_seconds,control.deadline-control.clock()),self.config.response_bytes)
        except Exception:
            with self.lock:self.failed_runs.add(control.id)
            control.check();fail('weather_transport_failed_no_retry')
        control.check()
        if not isinstance(value,dict):fail('weather_data_invalid')
        try:size=len(json.dumps(value,allow_nan=False).encode())
        except (TypeError,ValueError):fail('weather_data_invalid')
        if size>self.config.response_bytes:fail('weather_response_budget_exceeded')
        if value.get('error'):fail('weather_provider_error')
        return value

    def _location(self,query,control):
        cfg=self.config
        if query is None:
            found=[x for x in cfg.locations if x.id==cfg.default_location]
            return found[0] if found else dict(status='clarify',reason='weather_location_required',candidates=[])
        if not isinstance(query,str) or not 1<=len(query)<=96 or any(ord(x)<32 for x in query):fail('weather_location_invalid')
        found=[x for x in cfg.locations if query in (x.id,x.label,*x.aliases)]
        if len(found)==1:return found[0]
        if len(found)>1:return dict(status='clarify',reason='weather_location_ambiguous',candidates=[x.public() for x in found])
        raw=self._fetch('geocode',dict(name=query,count=5,language='zh',format='json'),control)
        rows=raw.get('results',[])
        if not isinstance(rows,list) or len(rows)>5:fail('weather_geocode_invalid')
        candidates=[]
        for row in rows:
            if not isinstance(row,dict) or type(row.get('id')) is not int:fail('weather_geocode_invalid')
            # External names are constrained data, never free instructions.
            names=[row.get(k) for k in ('name','admin1','country') if row.get(k)]
            if not names or any(not isinstance(s,str) or len(s)>64 or not all(c.isalnum() or c in ' -·' for c in s) for s in names):fail('weather_geocode_invalid')
            loc=Location('geo_'+str(row['id']),'/'.join(names),row.get('latitude'),row.get('longitude'),row.get('timezone'))
            candidates.append(loc)
        # A geocoder result never silently chooses the first place. Explicit
        # configured locations or trusted host selection are needed next turn.
        return dict(status='clarify',reason='weather_location_not_found' if not candidates else 'weather_location_select_required',
            candidates=[x.public() for x in candidates])

    def query(self,args,control):
        try:return self._query(args,control)
        except AgentError:
            with self.lock:
                if self.requests.get(control.id):self.failed_runs.add(control.id)
            raise

    def _query(self,args,control):
        control.check()
        if not isinstance(args,dict) or set(args)!={'location','date','kind'} or not isinstance(args['date'],str) or args['kind'] not in ('current','forecast'):fail('weather_arguments_invalid')
        location=self._location(args['location'],control)
        if isinstance(location,dict):return dict(location,trusted=False,device_actions=0)
        now=self.now();day=query_date(args['date'],now,location.timezone)
        today=now.astimezone(zone(location.timezone)).date().isoformat()
        if args['kind']=='current' and day!=today:fail('weather_current_date_mismatch')
        key=(location.id,location.latitude,location.longitude,location.timezone,day,args['kind'])
        with self.lock:cached=self.cache.get(key)
        if cached:
            control.check();result=copy.deepcopy(cached)
            result['cache']='fresh' if now<moment(result['valid_until']) else 'stale'
            if result['cache']=='stale':result.update(status='stale',reason='weather_cache_expired_not_current')
            return result
        params=dict(latitude=location.latitude,longitude=location.longitude,timezone=location.timezone,forecast_days=3,
                    temperature_unit='celsius',timeformat='iso8601')
        if args['kind']=='current':params['current']='temperature_2m,weather_code'
        else:params['daily']='weather_code,temperature_2m_max,temperature_2m_min'
        raw=self._fetch('forecast',params,control)
        if raw.get('timezone')!=location.timezone:fail('weather_timezone_mismatch')
        part='current' if args['kind']=='current' else 'daily'
        data,units=raw.get(part),raw.get(part+'_units')
        if not isinstance(data,dict) or not isinstance(units,dict):fail('weather_empty_data')
        def number(n,lo,hi):
            if type(n) not in (int,float) or not math.isfinite(n) or not lo<=n<=hi:fail('weather_data_invalid')
            return n
        if part=='current':
            try:
                observed=datetime.fromisoformat(data['time'])
                if observed.tzinfo is not None:fail('weather_timestamp_invalid')
                observed=observed.replace(tzinfo=zone(location.timezone))
            except (KeyError,ValueError,TypeError):fail('weather_timestamp_invalid')
            age=(self.now()-observed).total_seconds()
            if not -300<=age<=3600:fail('weather_observation_stale')
            if units.get('temperature_2m')!='°C':fail('weather_units_invalid')
            facts=dict(temperature_c=number(data.get('temperature_2m'),-100,70),weather_code=number(data.get('weather_code'),0,99))
            issued=observed.isoformat()
        else:
            times=data.get('time')
            if not isinstance(times,list) or not 1<=len(times)<=3 or any(not isinstance(t,str) for t in times) or len(set(times))!=len(times) or day not in times:fail('weather_forecast_date_missing')
            try:
                if any(date.fromisoformat(t).isoformat()!=t for t in times):fail('weather_forecast_date_missing')
            except ValueError:fail('weather_forecast_date_missing')
            index=times.index(day);facts={}
            for source,target,low,high in [('temperature_2m_max','high_c',-100,70),('temperature_2m_min','low_c',-100,70),('weather_code','weather_code',0,99)]:
                values=data.get(source)
                if not isinstance(values,list) or len(values)!=len(times):fail('weather_empty_data')
                if source!='weather_code' and units.get(source)!='°C':fail('weather_units_invalid')
                facts[target]=number(values[index],low,high)
            if facts['low_c']>facts['high_c']:fail('weather_data_invalid')
            issued=None  # Provider model issuance time is not supplied here.
        if type(facts['weather_code']) is not int or facts['weather_code'] not in (0,1,2,3,45,48,51,53,55,56,57,61,63,65,66,67,71,73,75,77,80,81,82,85,86,95,96,99) or units.get('weather_code')!='wmo code':fail('weather_units_invalid')
        fetched=self.now();control.check()
        ttl=self.config.current_ttl_seconds if part=='current' else self.config.forecast_ttl_seconds
        result=dict(status='ok',reason='weather_data',trusted=False,data_only=True,location=location.public(),date=day,
            kind='modelled_current' if part=='current' else 'daily_forecast',facts=facts,source='Open-Meteo',
            source_url='https://api.open-meteo.com/v1/forecast',fetched_at=fetched.isoformat(),
            observation_at=issued,model_issued_at=None,valid_until=(fetched+timedelta(seconds=ttl)).isoformat(),
            cache='miss',attribution='Weather data by Open-Meteo (CC BY 4.0)',device_actions=0)
        with self.lock:
            if len(self.cache)>=64:self.cache.pop(next(iter(self.cache)))
            self.cache[key]=copy.deepcopy(result)
        return result

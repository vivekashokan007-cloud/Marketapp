"""Offline issued-band ledger. No live decision authority or provenance authentication."""
import copy
import hashlib
import json
import math

SCHEMA='bnf_research_issued_band_v1'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def issue(*, model_id, expiry, instrument_key, side, origin_ms, target_ms, lower, upper, alpha=0.2):
    if any(not isinstance(x,str) or not x.strip() for x in (model_id,expiry,instrument_key)):
        raise ValueError('IDENTITY_MISSING')
    if side not in ('CE','PE') or type(origin_ms) is not int or type(target_ms) is not int or not 0<origin_ms<target_ms:
        raise ValueError('IDENTITY_OR_CLOCK_INVALID')
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in (lower,upper,alpha)) or not 0<alpha<1 or not 0<=lower<=upper:
        raise ValueError('INVALID_INTERVAL')
    body=dict(schema=SCHEMA, model_id=model_id,expiry=expiry,instrument_key=instrument_key,side=side,
              origin_ms=origin_ms,target_ms=target_ms,lower=float(lower),upper=float(upper),alpha=float(alpha))
    return dict(body,issue_id=digest(body))


def validate(forecast):
    if not isinstance(forecast,dict): raise ValueError('ISSUE_INVALID')
    keys=('model_id','expiry','instrument_key','side','origin_ms','target_ms','lower','upper','alpha')
    try: expected=issue(**{k:forecast[k] for k in keys})
    except (KeyError,TypeError,ValueError) as exc: raise ValueError('ISSUE_INVALID') from exc
    if forecast!=expected: raise ValueError('ISSUE_INVALID')
    return expected


def mature(ledger, forecast, *, actual, observation_ms, receipt_ms, asof_ms, capture_id):
    f=validate(forecast)
    if not isinstance(ledger,dict) or type(actual) not in (int,float) or not math.isfinite(actual) or actual<0:
        raise ValueError('OUTCOME_INVALID')
    if not isinstance(capture_id,str) or not capture_id.strip(): raise ValueError('OUTCOME_IDENTITY_MISSING')
    if any(type(t) is not int for t in (observation_ms,receipt_ms,asof_ms)) or not (
            f['target_ms']<=observation_ms<=receipt_ms<=asof_ms):
        raise ValueError('OUTCOME_CLOCK_INVALID')
    actual=float(actual); lo=f['lower']; hi=f['upper']; alpha=f['alpha']
    outcome=dict(issue_id=f['issue_id'],forecast=f,actual=actual,observation_ms=observation_ms,
                 receipt_ms=receipt_ms,capture_id=capture_id,covered=lo<=actual<=hi,
                 tail='LOWER' if actual<lo else 'UPPER' if actual>hi else 'INSIDE',
                 interval_score=(hi-lo)+(2/alpha)*(max(0,lo-actual)+max(0,actual-hi)))
    previous=ledger.get(f['issue_id'])
    if previous is not None:
        if previous!=outcome: raise ValueError('CONFLICTING_MATURITY')
        return copy.deepcopy(ledger),False
    new=copy.deepcopy(ledger); new[f['issue_id']]=outcome
    return new,True

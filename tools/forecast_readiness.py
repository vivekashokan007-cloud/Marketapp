"""Report the earliest unsupported future publication without guessing calendar or fee data."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from tools.bnf_artifact_job import next_session, upcoming_monthly_expiries
import ev_v12_calendar as cal
import ev_v12_fees as fees

def readiness(day, days=30):
    for delta in range(days + 1):
        when = datetime.combine(day + timedelta(days=delta), datetime.min.time(), ZoneInfo('Asia/Kolkata')).replace(hour=16, minute=15)
        try:
            session = next_session(int(when.timestamp()*1000))
            if not upcoming_monthly_expiries(session):
                return {'ready': False, 'publication_date': when.date().isoformat(), 'reason': 'NO_SUPPORTED_EXPIRY'}
            if datetime.fromisoformat(session).date() > fees.FEE_SUPPORTED_TO:
                return {'ready': False, 'publication_date': when.date().isoformat(), 'reason': 'FEES_UNSUPPORTED'}
        except cal.CalendarUnavailable as error:
            return {'ready': False, 'publication_date': when.date().isoformat(), 'reason': str(error)}
    return {'ready': True, 'days_checked': days}

if __name__ == '__main__':
    import json
    result = readiness(datetime.now(ZoneInfo('Asia/Kolkata')).date())
    print(json.dumps(result))
    raise SystemExit(0 if result['ready'] else 1)

"""Bounded research candidate cache bound to an already verified rolling issue.

The existing Paper card and monitor consume these through explicit candidate
configuration. Nothing in a remote packet can qualify its own model.
"""
import json
from pathlib import Path
import bnf_joint_path_v1 as joint
import bnf_rolling_projection_v1 as rolling

MAX_RAW_BYTES = 1048576
MAX_CAPSULES = 4


def attach(source, capsules):
    """Seal the host shortlist in the primary issue. One read installs one revision."""
    if "joint_capsules" in source:
        raise ValueError("source already has joint capsules")
    rolling.validate(source, source["session"], source["issued_ms"])
    body = {k: v for k, v in source.items() if k != "sha256"}
    body["joint_capsules"] = capsules
    packet = dict(body, sha256=rolling.digest(body))
    rolling.validate(packet, packet["session"], packet["issued_ms"])
    decode_issue(packet)
    return packet


def decode_issue(issue):
    """The protected primary issue covers the complete compressed bytes and weights."""
    packets = issue.get("joint_capsules", [])
    if not isinstance(packets, list) or len(packets) > MAX_CAPSULES:
        raise ValueError("joint shortlist size")
    if not packets:
        return []
    source = {k: v for k, v in issue.items() if k not in ("sha256", "joint_capsules")}
    source_sha = rolling.digest(source)
    decoded = []
    identities = set()
    for packet in packets:
        if not isinstance(packet, dict) or packet.get("source_projection_sha256") != source_sha:
            raise ValueError("joint primary issue changed")
        shape = packet.get("shape")
        if (not isinstance(shape, list) or len(shape) != 3 or any(type(x) is not int or x < 1 for x in shape)
                or shape[0] * shape[1] * shape[2] * 8 > MAX_RAW_BYTES):
            raise ValueError("joint decoded mobile limit")
        data = joint.validate(packet)
        # A mobile same-side vertical needs the actual issuer discount at each clock.
        if len(packet["keys"]) >= 2 and "discount_factors" not in packet:
            for col in (1,2):
                issued_side = {pair[col] for pair in source["pairs"]}
                if len(issued_side.intersection(packet["keys"])) >= 2:
                    raise ValueError("joint vertical discount curve missing")
        projection = packet["projection"]
        metadata = {k: v for k,v in projection.items() if k not in ("sha256","pairs","clocks")}
        if metadata != {k: v for k,v in source.items() if k not in ("pairs","clocks")}:
            raise ValueError("joint issuer metadata changed")
        indices = [source["pairs"].index(pair) for pair in projection["pairs"]]
        expected = [[t,[bands[i] for i in indices]] for t,bands in source["clocks"][:len(packet["times"])]]
        if projection["clocks"] != expected:
            raise ValueError("joint source clocks or bands changed")
        identity = (tuple(sorted(packet["keys"])), packet["times"][-1])
        if identity in identities:
            raise ValueError("duplicate joint contract and horizon")
        identities.add(identity)
        decoded.append((packet, data))
    return decoded


def _current(files_dir, session, now):
    path = Path(files_dir) / rolling.CACHE / (session + ".json")
    doc = rolling.read_document(str(path))
    if not doc or type(doc.get("installed_ms")) is not int or doc["installed_ms"] > now:
        raise ValueError("joint primary issue missing")
    issue = rolling.validate(doc["packet"], session, now)
    if issue.get("issue_basis") != "CURRENT_ISSUANCE" or now - issue["issued_ms"] >= rolling.REFRESH_MS:
        raise ValueError("joint primary issue stale or replayed")
    return issue


def install(files_dir, text, session, now):
    """Compatibility receipt for an already installed capsule. Never writes secondary state."""
    try:
        if not isinstance(text, str) or len(text.encode()) > rolling.MAX_BYTES:
            raise ValueError("joint mobile byte limit")
        packet = json.loads(text)
        issue = _current(files_dir, session, now)
        if not any(packet == approved for approved in issue.get("joint_capsules", [])):
            raise ValueError("capsule absent from installed issue")
        return dict(status="ALREADY_INSTALLED", sha256=packet["sha256"], issue_sha256=issue["sha256"])
    except (ValueError, KeyError, TypeError, OSError, OverflowError) as error:
        return dict(status="REFUSED", reason=str(error)[:120])


def available(files_dir, session, now):
    try:
        return decode_issue(_current(files_dir, session, now))
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        return []


def project(files_dir,states,session,now,fee_fn,budgets,margin_evidence,open_risk):
    import bnf_action_selector_v1 as sel
    import bnf_decision_plan_v1 as dp
    from collections import Counter
    packets=available(files_dir,session,now);rows=[];omitted=[]
    expiries={s['identity']['expiry'] for s in states.values()}
    atm={e:min(s['identity']['strike'] for s in states.values() if s['identity']['expiry']==e) for e in expiries}
    # Dynamic widths enumerate the provided menu; ATM does not restrict widths.
    candidates=sel.candidate_structures(states,atm,omitted,dynamic=True)
    for packet, data in packets:
        end=packet['times'][-1]
        if end <= now:
            continue
        sset=joint._decoded_scenario(packet,data,now,end)
        for c in candidates:
            keys={l['state']['instrument_key'] for l in c['legs']}
            if keys != set(packet['keys']):
                continue
            r=sel.evaluate_candidate(c,sset,fee_fn=fee_fn,budgets=budgets,margin_evidence=margin_evidence,open_worst_case_rupees=open_risk)
            r['horizon']=sset['horizon_identity']['name']
            r['joint_capsule_sha256'] = packet['sha256']
            rows.append(r)
    # This format's model id is deliberately not in the qualification registry.
    # Keep the connection executable while refusing unsupported promotion.
    if any(r['eligible'] for r in rows):raise ValueError('unqualified joint model unexpectedly eligible')
    refusals=Counter(reason for r in rows for reason in r['refusals'])
    if not packets:refusals['JOINT_PROJECTION_UNAVAILABLE']=1
    selection=dict(version=joint.MODEL,authority='RESEARCH_ONLY',action='WAIT',chosen=None,n_candidates=len(rows),n_eligible=0,
        candidates=rows,binding_refusal_counts=dict(refusals),horizon_refusals={},omitted_structures=omitted,expiry_eligibility={},policy=dict(sel.POLICY),budgets=sel.budgets_record(budgets),
        model_notes=dict(candidate_version=joint.MODEL,scope='ISOLATED_JOINT_PATH_REVIEW'))
    decision=dp.build_decision(selection,cutoff_ms=now,session_date=session,input_provenance=dict(scope='RESEARCH_ONLY', evaluated_capsules=sorted({r['joint_capsule_sha256'] for r in rows})))
    return dict(decision=decision,selection=selection,premium_projections=[])

def continuation(files_dir,plan,session,now):
    import bnf_decision_plan_v1 as dp
    ec=dp._ec(plan)
    keys={l['instrument_key'] for l in ec['legs']}
    deadline = ec["deadline_ms"]
    refusal = "JOINT_HELD_PROJECTION_UNAVAILABLE"
    for packet, data in available(files_dir,session,now):
        if keys != set(packet["keys"]):
            continue
        if now < deadline and deadline in packet["times"]:
            return joint._decoded_scenario(packet, data, now, deadline), None
        refusal = "JOINT_DEADLINE_NOT_COVERED"
    return None, refusal

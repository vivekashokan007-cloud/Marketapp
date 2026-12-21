# Independent review follow-up — engineering only
Do not apply these files to production, deploy a client, publish a model, or build an APK.

## Security prepare gate
The existing isolated prepare_rpc.sql and review_capture_clock/guard.sql remain the tested additive
design. The fixture-only guard must not be bypassed. Prepare a transactional migration from the
actual live signature/owner/ACL snapshot, reviewed by the owner and independently verified before
applying. The snapshot must include pg_proc signature/owner/ACL/SECURITY DEFINER/proconfig,
pg_class relacl/owner/RLS flags, pg_attribute column grants, pg_policies, schema ACLs, role
inheritance/default privileges, dependency edges, bucket access policies and server trigger
definitions; exclude credentials, actual user identifiers and storage payloads in review artifacts.
Compare all nine exact RPCs, 46 anonymous-write relations (including the materialized view),
trusted service and collector call sites, the authenticated Paper routes, and current client
contracts. Rollback must preserve original payloads and avoid re-opening anonymous routes after
enforcement. Additive prepare does not assign an owner to any historical object. Confirm
proof-of-possession and archive mapping before coordinated enforcement. No inference from a
single owner/device. No historical receipt-clock rewrite or untrusted training-source promotion.

## Runtime recovery boundaries
Evaluation intake is bounded per owner with a separate aggregate hard limit and byte-preserving
quarantine for invalid entries and orphan temporary entries. Valid foreign checkpoints remain
in place and can drain only with that owner's identity. No automatic deletion of quarantine.
A finite archive capacity can still require operator recovery. Transfer is at-least-once:
deduplicate by owner, run ID and run_sha256; raw staging is not cloud acknowledgement.
A recovered slot reservation generation preserves the damaged original in place and permits
market capture/forecasting while disabling scheduled post-scan admission for that session.
Manual Paper and independent position monitoring retain their existing paths. No automatic
claim of reconciliation or clearing of the safety hold. No generation reset if recovery
storage itself is unavailable. Test physical crash and device recovery before activation.

The structural-risk long-first comparator already runs as research-only selection evidence.
Keep active incumbent and frozen study definitions unchanged until independent prospective
qualification; debit verticals remain in the incumbent for the frozen comparison, not in the
long-first challenger. The independent scorer rechecks mark/close agreement and cadence using
the frozen dated calendar and the fixed 5-minute monitor interval. No retrospective tuning.

Native WebView denies subframe navigations in addition to the existing PWA frame-src none.
This is defense in depth, not proof that JavascriptInterface is unreachable in every local
or same-origin document; replacing the bridge with a main-frame-origin checked message
interface and testing all native bridge methods remains a separate compatibility task.
EV mode is default-off, but the installed phone preference must be verified before retiring
its producer; no telemetry data is deleted. Version bump is reserved for approved candidate.

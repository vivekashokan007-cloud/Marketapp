# Native bridge compatibility boundary

The native activity no longer installs the complete NativeBridge object as a
JavascriptInterface. A WebMessageListener accepts a document capability only
from the native-reported main frame and exact HTTPS origin, and validates the
application document route. Document-start code installs a synchronous facade
only in that top-level document. A one-method compatibility dispatcher requires
the document's unguessable capability, restricts calls to annotated method
names and validates JSON argument types. Navigation, restored-checkpoint reload,
renderer loss and destruction revoke or replace the grant. No raw fallback is
installed when the required WebView features are unavailable.

This is a hybrid compatibility migration, not a pure asynchronous message
bridge. NativeBridge's existing synchronous return contract is retained.
JavascriptInterface does not identify the calling frame for each RPC. The
capability grant is main-frame attested; the compatibility call is authorized by
possession. Trusted same-origin top-level JavaScript, including code able to
access that window under normal same-origin rules, remains privileged. CSP and
navigation restrictions remain necessary. Do not describe this as complete
isolation from a compromised trusted application script or as per-call frame
attestation. A full async-only consumer migration remains separate work.

Tests cover origin and frame rejection, exact routes, typed values, denied
unannotated/reflection names, revoked document keys, malformed calls, all current
annotated method signatures and facade read/write/void semantics. These are not
Chromium integration tests. The phone must verify cold start, first bridge call,
listener/document-start ordering, reload, checkpoint restore, sign-in and normal
Paper admit/hold/exit. Also check unsupported providers: show the WebView update
message, keep native recovery available and never silently reinstall the old
object. Independent native position protection retains its existing authority.

Reference: Android developer documentation on native WebView bridges:
https://developer.android.com/develop/ui/views/layout/webapps/native-api-access-jsbridge
https://developer.android.com/privacy-and-security/risks/insecure-webview-native-bridges

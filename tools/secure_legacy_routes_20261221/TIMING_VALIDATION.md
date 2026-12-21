# Timing correction validation

Validate the source changes from eb290f445bcdcc2448ef7b5216e2a6ae1835852a using the existing Six batch integration validation workflow. This workflow runs JVM unit tests, Python and PWA checks, and isolated database rehearsals. It has no APK assembly or publishing task.

The paired PWA UI review source is on MarketVivi branch review/timing-freshness-20261221 at 8795ec8f668a1ae62fc31da6b10fa91a37c038ee. Its local tests passed (444 tests). The Android candidate identity stays pinned to the installed b567 PWA for this native-only validation. Candidate staging and a versioned paired build remain separate, before any APK build.

Production upload recovery is already active. Current phone queue emptiness cannot be inferred from server rows and needs a new phone diagnostic export. The early OPEN_REF_MISSING/WARMUP snapshots have no PC2 decisions, and Pc2CompactBatch deliberately creates no batch for an empty decision set.

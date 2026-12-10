# Tool-call error classification

- Base discovery: fork HEAD is `nostr-adapter`, an adapter-only orphan lacking agent core. Implementation/PR base is fleet `fork/main` at `83682c5bea`; no existing experiment changes copied.
- Root cause: stream assembly treats every unrepairable JSON payload as token truncation and replaces upstream finish reason with `length`.
- Plan: preserve finish reason, mark invalid tool arguments internally, reject through existing bounded invalid-response recovery rather than token-boost recovery. Genuine `length` and missing-finish stream-drop handling remain unchanged.
- Safety: no splitting concatenated calls; no accumulator/router/provider/cap changes; no runtime edits/restarts. Existing repair semantics are not broadened.
- Gates: RED regression first; affected offline suites through canonical runner. Full ~39k suite and independent cross-family review deferred to parent (bounded focused task; no provider calls authorized here). No merge/deploy by worker.

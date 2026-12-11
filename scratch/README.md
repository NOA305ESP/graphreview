# scratch/

Proof artifacts for docs/PROOF2.md. Nothing here is source code.

- `breaking-change.patch` — a unified diff that adds a required parameter
  (`actor: string`) to `transitionWalletPassStatus` in
  `packages/wallet/src/index.ts` of Redeemly-main. It was produced by
  copying `~/workspace/redeemly-audit/Redeemly-main` into this directory,
  editing the copy, and running
  `diff -u --label a/packages/wallet/src/index.ts --label b/packages/wallet/src/index.ts`.
  The copied tree was deleted after the diff was captured; the original
  repository was never modified. To recreate: copy the repo, insert
  `  actor: string,` after line 257 of `packages/wallet/src/index.ts`,
  and re-run the diff command above.

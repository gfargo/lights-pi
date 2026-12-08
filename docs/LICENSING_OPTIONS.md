# Licensing backend: options compared

> Research snapshot, **7 Dec 2026**. Vendor prices are the vendors' public
> list prices on that date, so check them again before signing up. Items marked
> *unconfirmed* could not be read from an official source. The rules the app
> enforces are in [LICENSING.md](LICENSING.md).

## What we need

- **Offline / air-gapped activation.** Rigs live in studios and venues with no
  internet, and the Pi has no screen.
- **A signed licence file checked without a network.** The check must run
  in pure Python on a Pi 3 (armhf or aarch64), on macOS and on Windows.
- **Device seat limits with deactivation.**
- **A 30-day trial.**
- **Perpetual fallback.** Builds released before the end of updates run
  forever.
- **Low cost at small volume** (hundreds of licences in year one).
- **A merchant of record** that issues a key on purchase.

## Summary

| | Keygen (keygen.sh) | Cryptlex (LexActivator) | Build our own |
|---|---|---|---|
| **Offline activation** | Yes, on every tier including the free one. A signed *machine file* is checked out for a machine and moved by USB or email. Its TTL is configurable; `ttl=null` makes it perpetual. | Yes, from Starter. A request file goes from the machine to the portal, and a response file comes back. A REST endpoint can automate it. Node-locked licences only. | Yes, by design. The portal issues a signed file for a device ID, and the user uploads it in the web UI. |
| **Signed file, checked without their SDK** | Yes. Armoured base64 JSON `{enc, sig, alg}` with `base64+ed25519` by default. Keygen publishes a Python verification example, and about 20 lines with `cryptography` will do. | The SDK verifies signed responses itself. The format and algorithm are not documented, so we would need to ship their native library (*unconfirmed* whether it can be avoided). | Yes. `licence.py`: Ed25519 over a JSON payload, pinned public keys. |
| **Seats and deactivation** | Per-policy machine limits and API deactivation. Heartbeats can reap dead machines. Offline deactivation is *unconfirmed*; a short TTL on the file lets seats lapse. | Activation limit per licence. Offline deactivation is a request file plus deleting the activation in the portal. | We build seat counting, deactivation and transfers. |
| **Trials** | No trial feature as such. A trial is modelled as a short policy, one per machine fingerprint. | Built in. *Verified* trials are node-locked and tracked by the server, so a reinstall does not reset them, and the SDK detects clock tampering. | We build it. `licence.py` already handles signed trial files and a floored clock. The server keeps one trial per device ID. |
| **Perpetual fallback** | Yes: `expirationStrategy = MAINTAIN_ACCESS`, with the app comparing its release date against the licence expiry. | Yes: maintenance policies, `SetReleaseVersion()` and `maxAllowedReleaseVersion`. | Yes: `updates_until` against the build date. |
| **Pricing at small volume** | Free "Dev" tier: up to 100 ALUs (licences active in the last 90 days) and 10 releases, as a hard cap. Paid Std/Ent prices did not load (rendered by JS), so they are *unconfirmed*. Self-hosted CE is free. | No free tier, only a 30-day evaluation. Starter is **$100/mo** for 1,000 active activations. Growth is $300/mo and Business $600/mo. Billed on active activations. | Roughly **$0–20/mo**. Vercel (Pro if Hobby's non-commercial terms apply), Neon Free with 1 GB, and Upstash Free with 500K commands/mo cover this volume. |
| **Python SDK** | No official SDK; Keygen's examples use plain REST. `keygen-py` is unofficial and wraps the Rust `keygen-rs`, with armv7l/aarch64/macOS/Windows wheels. We would not need it. | Official `cryptlex.lexactivator`: pure Python over the native `libLexActivator`. Pi 3 **armhf** support is *unconfirmed* (forum threads show armv7 builds supplied on request). | None needed. |
| **Merchant of record** | Official Paddle guide and example repo (Node). | Official Paddle guide: create on `transaction.completed`, revoke on cancel. Stripe and FastSpring are also supported. | A Paddle webhook calls our issue function. |
| **Self-host** | CE under the Fair Core License, which needs Docker, x86_64, Postgres and Redis. Check whether the licence's "competing use" clause allows our use. | Enterprise only, on custom pricing. | We own it. |

### Merchant of record

- **Lemon Squeezy is shutting down.** It stopped taking new stores on
  16 Nov 2026 and stops processing payments on **31 Mar 2027**. Stripe, its
  owner, is moving sellers to Stripe Managed Payments. Don't build on it.
  Its built-in licence-key API (activate, validate and deactivate with an
  activation limit) had no signed offline files anyway.
- **Paddle** has no built-in licence management, so the seller generates
  keys. A `transaction.completed` webhook is the standard hook for every
  option above.
- **Stripe Managed Payments** (Stripe as merchant of record) is the other
  candidate. Its product and tax coverage was not checked here.

## Recommendation: build our own, keep Keygen as plan B

1. **The app-side check is the same in every option.** Offline rigs mean
   the trust anchor has to be a signed file checked locally, with coverage
   decided by build date. `licence.py` already does that. The vendor would
   only run the server side: issuing keys, counting seats and the portal.
2. **Cryptlex is out for the Pi.** It needs a native library in the
   process, Pi 3 armhf support is unconfirmed, and the $100/mo floor sits
   before the first sale. It is the best of the three at trials and offline
   flows, and that is why LightBurn uses it. But LightBurn runs on desktops,
   not on a headless Pi 3.
3. **Keygen fits technically, but the price is unclear.** Its Ed25519
   machine files are close to our format, and `MAINTAIN_ACCESS` is our
   perpetual fallback. But the free tier stops at 100 active licences, the
   paid prices aren't published, and trials still need modelling. If the
   server work grows, Keygen is the fallback. Changing `split_licence` /
   `parse_payload` to read Keygen machine files is a small change, and
   `evaluate` would not change.
4. **The server side is small and fits the existing Vercel setup.** It
   needs:
   - Paddle webhook → create licence → email key (idempotent);
   - `POST /activate` (key, device ID) → signed file, with an atomic seat
     count;
   - `POST /deactivate`, `POST /trial` (one per device ID) and
     `POST /refresh`;
   - a portal page for offline activation (key + device ID → file) and
     releasing seats;
   - refund/chargeback → revoke;
   - rate limiting on activation and trial (Upstash);
   - signing key in an env var, public keys baked into builds, and a rotation
     plan (`evaluate` already accepts several keys);
   - an admin view (a Neon table and a protected page is enough at first).

   Estimate: about a week of focused work, plus email deliverability.

Risks of building our own: we own abuse handling, key custody and support
tooling, and there's no dashboard out of the box. These are mitigated by
low volume and by the fact that a lost or abused key is a revocation, not a
breach. The private key never ships in the app.

## Sources

- Keygen: [pricing](https://keygen.sh/pricing/) ·
  [machines / machine files](https://keygen.sh/docs/api/machines/) ·
  [cryptography](https://keygen.sh/docs/api/cryptography/) ·
  [perpetual licences](https://keygen.sh/docs/choosing-a-licensing-model/perpetual-licenses/) ·
  [activating machines](https://keygen.sh/docs/activating-machines/) ·
  [self-hosting](https://keygen.sh/docs/self-hosting/) ·
  [licence](https://keygen.sh/license) ·
  [Paddle integration](https://keygen.sh/integrate/paddle) ·
  [Python verification example](https://github.com/keygen-sh/example-python-cryptographic-verification) ·
  [keygen-py (unofficial)](https://pypi.org/project/keygen-py/)
- Cryptlex: [pricing](https://cryptlex.com/pricing) ·
  [LexActivator](https://cryptlex.com/docs/sdks-and-apis/lexactivator) ·
  [offline activation](https://cryptlex.com/docs/node-locked-licenses/offline-activations) ·
  [verified trials](https://cryptlex.com/docs/timed-trials/verified-trials) ·
  [maintenance policies](https://cryptlex.com/docs/licensing-models/software-maintenance-and-support) ·
  [Paddle](https://cryptlex.com/docs/web-integrations/using-paddle) ·
  [ARM32 forum thread](https://forums.cryptlex.com/t/arm32-support-on-linux/1794)
- Lemon Squeezy: [licence API](https://docs.lemonsqueezy.com/help/licensing/license-api) ·
  [shutdown coverage](https://mjtsai.com/blog/2026/11/19/lemon-squeezy-shutting-down/) ·
  [migration notes](https://checkoutpage.com/blog/lemon-squeezy-shutting-down)
- Paddle: [legacy licence SDK (unsupported)](https://developer.paddle.com/reference/sdks/windows/license-activation)
- Hosting: [Vercel Hobby](https://vercel.com/docs/plans/hobby) ·
  [Neon pricing](https://neon.com/pricing) ·
  [Upstash Redis pricing](https://upstash.com/pricing/redis)

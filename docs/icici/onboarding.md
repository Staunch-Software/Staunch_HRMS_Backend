# ICICI API onboarding: certificate, static IP, callback URL

ICICI asks for three things before enabling the Composite Pay (bulk salary)
API: a 4096-bit certificate, a static public IP and a callback URL.

## 1. The 4096-bit certificate (payload encryption)

ICICI encrypts every API message both ways with RSA + AES
(Composite_Pay_API_1.23.pdf pages 77-78):

- **We send:** a random AES key encrypts the request, and ICICI's
  certificate encrypts that AES key. Only ICICI's private key can open it.
- **ICICI sends** (responses and callbacks): the same, with **our**
  certificate. Only our private key can open it.

So each side gives the other its certificate (public key) and keeps its
private key.

### Steps

1. **Make the key pair** on the production server, in a folder outside the
   repository:

   ```
   cd backend
   .venv\Scripts\python.exe scripts\generate_icici_keys.py --out C:\Staunch\icici_keys --common-name hr.staunchtec.com
   ```

   It writes:

   | File | What it is | Who gets it |
   |---|---|---|
   | `staunch_icici_private.key` | 4096-bit RSA private key | Nobody. Stays on the server |
   | `staunch_icici.cer` | Self-signed certificate with our public key, valid 2 years | ICICI |
   | `staunch_icici.csr` | Signing request | A certificate authority, only if ICICI insists on CA-signed |

   The same with OpenSSL, if ICICI asks how it was made:
   `openssl req -newkey rsa:4096 -nodes -keyout staunch_icici_private.key -x509 -sha256 -days 730 -subj "/C=IN/ST=Tamil Nadu/L=Chennai/O=Staunch Software/CN=hr.staunchtec.com" -out staunch_icici.cer`

2. **Protect the private key:** only the account that runs the backend may
   read it (folder Properties > Security). Back it up somewhere safe. If it
   leaks, make a new pair and send ICICI the new certificate.
3. **Email `staunch_icici.cer` to ICICI** with the printed SHA-256
   fingerprint, so they can check it arrived unchanged.
4. **Receive ICICI's certificate** (UAT first, live later) and save it next
   to ours, e.g. `C:\Staunch\icici_keys\icici_uat.cer`.
5. **Configure `backend/.env`** and restart the backend:

   ```
   ICICI_ENCRYPTION_ENABLED=True
   ICICI_BANK_CERT_PATH=C:\Staunch\icici_keys\icici_uat.cer
   ICICI_CLIENT_PRIVATE_KEY_PATH=C:\Staunch\icici_keys\staunch_icici_private.key
   ```

6. **Renew before expiry** (2 years): make a new pair, send the new
   certificate to ICICI, switch the paths on the agreed date.

Self-signed is normal for payload encryption. If ICICI says it must be
CA-signed, send `staunch_icici.csr` to a CA (e.g. a DigiCert, Sectigo or
eMudhra reseller), and give ICICI the certificate the CA returns. The
private key stays the same.

## 2. Static public IP

ICICI accepts API calls only from allow-listed IPs: the public address the
**production server** uses on the internet. Get a static IP from the
internet provider (or a reserved IP on a cloud server) and send it to ICICI
for UAT and for live.

## 3. Callback URL

ICICI posts payment results to:

```
https://hr.staunchtec.com/api/v1/icici/callback/<ICICI_CALLBACK_TOKEN>
```

- `<ICICI_CALLBACK_TOKEN>` is a long random secret in `backend/.env`.
  Without it, or with a wrong one, the URL answers 404. Make one with:
  `.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(24))"`
- `ICICI_CALLBACK_ALLOWED_IPS`: ICICI's source IPs (ask them), comma-separated.
  Other addresses get 403. Blank accepts any address.
- A GET on the URL answers `{"status": "ok"}`, for ICICI to test it.
- POST: the packet is decrypted with our private key if encrypted, saved in
  the `icici_callbacks` table, matched to the disbursement batch by the ICICI
  file sequence number or unique id, noted on the batch, and written to
  Activity History. The reply is `{"status": "SUCCESS"}`. A packet that
  cannot be read is still saved, with the error, and answered with
  `{"status": "RECEIVED"}`.
- Per-employee payment statuses still come from the status check (Reverse
  MIS) on the disbursement screen; the callback does not replace it.

### What the server needs for the URL to work

1. DNS: an `A` record `hr.staunchtec.com` -> the static public IP.
2. Router/firewall: port 443 (and 80, for certificate renewal) forwarded to
   the server.
3. HTTPS with a CA-signed certificate in front of the backend. This is a
   different certificate from step 1. The simplest is Caddy, which gets and
   renews a free Let's Encrypt certificate itself (`Caddyfile`):

   ```
   hr.staunchtec.com {
       reverse_proxy /api/* 127.0.0.1:8010
       reverse_proxy 127.0.0.1:3001
   }
   ```

   IIS with win-acme or nginx with certbot work too. If ICICI wants the
   HTTPS certificate in 4096 bits as well: certbot `--rsa-key-size 4096`,
   Caddy `key_type rsa4096`.
4. `.env`: `ICICI_CALLBACK_TOKEN=...`, then restart the backend.

## What to send ICICI

- `staunch_icici.cer` and its SHA-256 fingerprint.
- The static public IP of the production server.
- The callback URL (with the token) for UAT and for live.

Ask them for:
- Their certificate (UAT and live).
- The UAT credentials: API key, CORP ID, USER ID, AGGR ID, AGGR NAME, URN.
- The IPs their callbacks come from.
- A sample callback packet for **Bulk Payment** (the API document has
  samples only for UPI and iNEFT).
- Whether the callback is encrypted, and whether they expect a particular
  reply.

# Isolated hybrid TLS pilot (Linux)

## Boundary and results

The normal remote deployment terminates HTTPS in Nginx. Neither the Python
Server nor the separate remote OTLP ingress is itself a TLS terminator. This
pilot selects the authenticated Server portal, not OTLP or an external SaaS.
It uses the existing Nginx/OpenSSL stack in an isolated QA prefix:

```text
OpenSSL client / native Python client
    -> Nginx edge (TLS)
    -> Nginx origin terminator (TLS)
    -> actual Python Server (HTTP, ephemeral loopback only)
```

The origin TLS listener is part of the isolated candidate, not an assertion that
the existing deployment already encrypts its internal HTTP hop. The final
terminator-to-application hop remains HTTP and is not counted as post-quantum.

Validated on Linux with Nginx 1.30.8 and OpenSSL 3.5.10. The native Python client
uses system OpenSSL 3.0.13 and is deliberately restricted to X25519. Every request
opens a new connection; session caches, tickets and upstream session reuse are off.
Nginx `$ssl_curve` and `$ssl_protocol` record the actual negotiated groups on
both TLS listeners, without request bodies, credentials or session tokens.

| Profile | Client -> proxy | Proxy -> origin | Outcome |
|---|---|---|---|
| Hybrid required | TLS 1.3 X25519MLKEM768 | TLS 1.3 X25519MLKEM768 | Health, login, config save/reload and CSRF rejection pass |
| Hybrid required, classic-only clients | Handshake rejected | No application request | Both OpenSSL forced to X25519 and native Python rejected |
| Hybrid required, classic-only upstream | Hybrid edge; HTTP 502 | Handshake rejected | No silent fallback at origin |
| Compatible | TLS 1.3 X25519 for classic client | TLS 1.3 X25519MLKEM768 | Accepted compatibility; not an end-to-end PQC result |
| Rollback to classic | TLS 1.3 X25519 | TLS 1.3 X25519 | Classic access and saved configuration preserved; hybrid-only client rejected |

Both clients and the proxy verify the certificate chain and hostname. A wrong
client-side hostname fails TLS; a wrong origin hostname produces 502. Secure
session cookies and the application's authentication/CSRF checks remain enabled.
Temporary RSA certificates are used: their signatures and stored data are not
claimed to be post-quantum. Claude/Codex clients, SaaS connections, production and
other repositories are outside this pilot. No results from other projects apply.

## Reproduce without replacing system software

Build official sources in a new disposable directory. This uses a minimal Nginx
configuration without rewrite or gzip modules; it is not a production build recipe.
No package manager, Docker, daemon installation or system trust changes are needed.
Compiler, make, Perl, Python 3.11+ and curl are required.

```bash
qa_dir="$(mktemp -d)"
cd "$qa_dir"
curl --fail --location --proto '=https' https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz -o openssl.tar.gz
echo '809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03  openssl.tar.gz' | sha256sum -c -
curl --fail --location --proto '=https' https://nginx.org/download/nginx-1.30.8.tar.gz -o nginx.tar.gz
echo 'f867314ada32e717b949930859656c48a72dc6657aec598db58af2f98a40e1c1  nginx.tar.gz' | sha256sum -c -
tar -xzf openssl.tar.gz
tar -xzf nginx.tar.gz
cd openssl-3.5.10
./Configure --prefix="$qa_dir/openssl" --openssldir="$qa_dir/openssl/ssl" no-shared no-tests
make -j4
make install_sw
cd ../nginx-1.30.8
./configure --prefix="$qa_dir/nginx" --with-http_ssl_module --without-http_rewrite_module --without-http_gzip_module --with-cc-opt="-I$qa_dir/openssl/include" --with-ld-opt="-L$qa_dir/openssl/lib64"
make -j4
make install
```

From the clean GovernanceAIAdvisor source directory, run:

```bash
python3 tools/pqc_pilot.py --nginx "$qa_dir/nginx/sbin/nginx" --openssl "$qa_dir/openssl/bin/openssl" --output "$qa_dir/result"
```

The output directory must not already exist. The runner creates only temporary
accounts, a private database, a temporary CA and loopback listeners. It stops its
processes on success or failure. Keep the output private: certificates, keys and
database belong to the test and must never be committed. `evidence.json` contains
the negotiated group assertions, compatibility/rollback results and scope.

Rollback in this pilot stops only its temporary Nginx process and restarts it
with `ssl_ecdh_curve X25519` and upstream `Groups X25519`. It verifies preserved
application state and does not restore or mutate an active deployment.

The application's existing Linux regression and backup/restore baseline is reused;
this pilot adds TLS boundary checks instead of treating simulated SaaS as a migration.
Its results are QA evidence, not a production deployment or security certification.

## Upstream references

- [OpenSSL supported groups](https://docs.openssl.org/3.5/man3/SSL_CTX_set1_curves/)
- [Nginx TLS groups and negotiated curve](https://nginx.org/en/docs/http/ngx_http_ssl_module.html#ssl_ecdh_curve)
- [Nginx upstream TLS configuration](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_ssl_conf_command)
- [Official OpenSSL releases](https://openssl-library.org/source/)
- [Official Nginx releases](https://nginx.org/en/download.html)

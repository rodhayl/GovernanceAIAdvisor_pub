# Security

Do not post credentials, session tokens, customer data or private endpoints in
public issues. Use GitHub's private vulnerability reporting facility if enabled;
otherwise contact the repository owner privately before sending sensitive details.

The server binds to loopback by default. A remote deployment needs an authenticated
HTTPS perimeter and a verified certificate chain. Never use `--insecure` or turn
off hostname validation to make a connection pass. The TLS pilot is an isolated QA
exercise, not a deployment command or a security certification.

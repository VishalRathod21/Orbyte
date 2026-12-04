# Content-Security-Policy for the application (HTML and static files). docs/security-headers.md
# explains every directive. No 'unsafe-inline', no 'unsafe-eval', no wildcard, no other origin.
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'none'; object-src 'none'; frame-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'" always;

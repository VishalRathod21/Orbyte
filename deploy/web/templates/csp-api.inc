# Content-Security-Policy for API responses: JSON is data, never a document. If a browser is
# ever tricked into rendering one, it may load and run nothing.
add_header Content-Security-Policy "default-src 'none'; frame-ancestors 'none'" always;

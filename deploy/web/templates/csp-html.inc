# Content-Security-Policy for the HTML document. Same as csp-app.inc plus one style nonce:
# $request_id is 16 random bytes, new for every response, and is also substituted into
# index.html's <meta property="csp-nonce">. The app gives it to the one library that creates a
# <style> element at run time (the dialog scroll lock). Scripts get no nonce: script-src 'self'.
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'nonce-$request_id'; img-src 'self'; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'none'; object-src 'none'; frame-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'" always;

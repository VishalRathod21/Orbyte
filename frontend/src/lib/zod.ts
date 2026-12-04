/**
 * The app's zod. Import `z` from here, never from "zod" directly (lint enforces it).
 *
 * zod compiles object parsers with `new Function` when it can, and probes for that ability.
 * The production Content-Security-Policy has no 'unsafe-eval', so the probe is blocked and
 * reported as a violation even though zod then falls back. `jitless` skips both the probe and
 * the compiled path; the interpreted parser gives identical results, and form-sized schemas
 * gain nothing from compilation.
 */
import { z } from "zod";

z.config({ jitless: true });

export { z };

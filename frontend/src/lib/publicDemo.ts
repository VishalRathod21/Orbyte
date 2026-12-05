/**
 * The public read-only demo (deploy/cloud-demo).
 *
 * The demo's edge puts <meta name="orbyte-public-demo" content="1"> into every HTML response.
 * Nothing else sets it, so an ordinary installation never shows the demo's entry link or notice.
 * The flag only changes what is offered: every rule of the demo is enforced by the edge and by
 * the API, not here.
 */
export const PUBLIC_DEMO_ENTRY = "/try-demo";

export function isPublicDemo(doc: Document = document): boolean {
  return doc.querySelector('meta[name="orbyte-public-demo"]')?.getAttribute("content") === "1";
}

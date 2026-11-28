import { api, me, session } from "@/lib/api";
import { CONNECT_COOKIE, CONNECT_COOKIE_PATH, CONNECT_MAX_AGE, OAUTH_CONNECTORS } from "@/lib/oauth-connect";
import { fail, json, readBody } from "@/lib/respond";

/**
 * Start a Connect button: a page's own request (same origin, JSON, its mode
 * said), never a link, so no page elsewhere can start a connection in the
 * person's name. Asks the API for the system's approval link (it issues a
 * state bound to this tenant and this signed-in account), keeps the state in
 * a short httpOnly cookie for the return, and answers the link for the page
 * to go to. `tenant` names a merchant; the API's subtree guard decides.
 * Shopify also takes `shop`, the store the person named: the API checks it
 * is a store's myshopify.com name and binds the state to it.
 */
export async function POST(req: Request, { params }: { params: Promise<{ name: string }> }) {
  const body = await readBody<{ tenant?: unknown; shop?: unknown }>(req);
  if (body instanceof Response) return body;
  const { name: connector } = await params;
  if (!OAUTH_CONNECTORS.has(connector)) return fail("no such connector", 404);
  const token = await session();
  if (!token) return fail("signed out — sign in again", 401);
  const merchant = typeof body.tenant === "string" && body.tenant ? body.tenant : null;
  const tenant = merchant ?? (await me())?.id;
  if (!tenant) return fail("signed out — sign in again", 401);
  const back = merchant ? `/merchants/${encodeURIComponent(merchant)}?tab=connections` : "/settings#own-connections";
  let shop: { shop_domain: string } | undefined;
  if (connector === "shopify") {
    const named = typeof body.shop === "string" ? body.shop.trim() : "";
    if (!named || named.length > 255) return fail("Name your store: its myshopify.com address", 400);
    shop = { shop_domain: named };
  }

  const r = await api<{ url: string; state: string }>(
    `/v1/tenants/${encodeURIComponent(tenant)}/connectors/${connector}/authorize`,
    { method: "POST", session: token, ...(shop ? { body: shop } : {}) },
  );
  if (!r.ok) return fail(r.detail, r.status);
  if (!r.data.url.startsWith("https://")) return fail("the approval link isn't one Okwan can send you to", 502);
  const res = json({ url: r.data.url });
  res.cookies.set(CONNECT_COOKIE, JSON.stringify({ s: r.data.state, t: tenant, b: back, c: connector }), {
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    // Lax: the cookie rides the top-level GET back from the system.
    sameSite: "lax",
    path: CONNECT_COOKIE_PATH,
    maxAge: CONNECT_MAX_AGE,
  });
  return res;
}

import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import { api, session } from "@/lib/api";
import {
  CONNECT_COOKIE, CONNECT_COOKIE_PATH, DONE_COOKIE, DONE_MAX_AGE, type Done, OAUTH_CONNECTORS, publicUrl, readPending,
} from "@/lib/oauth-connect";

type Connected = { connected: boolean; test?: { status?: string; rows?: number; detail?: string } };

/**
 * Where the system sends the person back. The state must match the one
 * this browser started with, for this system; the API checks it again
 * against the tenant and the signed-in account, swaps the code for tokens
 * it keeps, and runs the test read. Nothing secret reaches the browser or
 * the result page. Shopify signs its redirect, so the API is handed the
 * query exactly as it arrived, to check the signature with Okwan's secret.
 */
export async function GET(req: Request, { params }: { params: Promise<{ name: string }> }) {
  const { name: connector } = await params;
  if (!OAUTH_CONNECTORS.has(connector)) return new NextResponse("Not found", { status: 404 });
  const url = new URL(req.url);
  const code = url.searchParams.get("code");
  const state = url.searchParams.get("state");
  const pending = readPending((await cookies()).get(CONNECT_COOKIE)?.value);
  // Only the return of this browser's own connection, for this system and
  // with its state, acts on it. Anything else (a link from another site, a
  // return for the other system, a state that is not this browser's) is
  // refused in the dashboard's own words and leaves the connection in
  // flight as it was, so no link can cancel it or say how it ended.
  const ours = pending !== null && pending.c === connector && state !== null && pending.s === state;
  const back = ours ? pending.b : "/integrations";

  // What happened goes to the result page in a cookie, never in its address:
  // a link to that page can then neither write its words nor its Back.
  const finish = (q: Partial<Done> & { result: Done["result"] }, ended: boolean) => {
    const res = NextResponse.redirect(publicUrl(req, `/integrations/${connector}/done`), 303);
    if (ended) res.cookies.set(CONNECT_COOKIE, "", { path: CONNECT_COOKIE_PATH, maxAge: 0 });
    // `c` and `t`: which system and whose connection, so the result page
    // shows this only on this system's page, to the account it was for.
    const whose = { c: connector, t: ours ? pending.t : "" };
    res.cookies.set(DONE_COOKIE, JSON.stringify({ reason: "", test: "", rows: "", detail: "", ...q, back, ...whose }), {
      httpOnly: true,
      secure: process.env.NODE_ENV === "production",
      sameSite: "lax",
      path: CONNECT_COOKIE_PATH,
      maxAge: DONE_MAX_AGE,
    });
    return res;
  };

  const notHere = "This connection wasn't started in this browser, or took over ten minutes.";
  if (!ours) return finish({ result: "error", reason: notHere }, false);
  if (url.searchParams.get("error")) return finish({ result: "declined" }, true);
  if (!code) return finish({ result: "error", reason: notHere }, true);
  const token = await session();
  if (!token) return NextResponse.redirect(publicUrl(req, "/signup?mode=signin"), 303);
  const r = await api<Connected>(
    `/v1/tenants/${encodeURIComponent(pending.t)}/connectors/${connector}/callback`,
    {
      method: "POST",
      session: token,
      body: connector === "shopify" ? { query: url.search.replace(/^\?/, "") } : { code, state },
      navigation: true,
    },
  );
  if (!r.ok) return finish({ result: "error", reason: r.detail }, true);
  const test = r.data.test ?? {};
  return finish({
    result: "connected",
    test: test.status ?? "",
    rows: String(test.rows ?? ""),
    detail: test.detail ?? "",
  }, true);
}

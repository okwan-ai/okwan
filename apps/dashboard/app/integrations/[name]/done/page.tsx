import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { tenantTree } from "@/lib/api";
import { connectCopy } from "@/lib/connect-copy";
import { FOLD_READS, railLabel } from "@/lib/finding";
import { requireTenant } from "@/lib/guard";
import { configured, connectors, railState } from "@/lib/merchants";
import { connectedFor, merchantNext, type NextStep, workspaceNext } from "@/lib/next-step";
import { DONE_COOKIE, readDone } from "@/lib/oauth-connect";
import { ButtonLink } from "../../../_components/ui/button";
import { Card, CardBody, CardHeader } from "../../../_components/ui/card";
import { PageHeader } from "../../../_components/ui/page-header";

export const metadata = { title: "Connect" };

const KNOWN = new Set(["gusto", "shopify"]);

/** Where a Connect button lands: connected and what the test read, or why
 *  not. What it says comes from the callback's cookie, never the address, so
 *  no link can make this page say something happened or send Back elsewhere. */
export default async function ConnectDone({ params }: { params: Promise<{ name: string }> }) {
  await requireTenant();
  const { name: connector } = await params;
  if (!KNOWN.has(connector)) notFound();
  const label = railLabel(connector);
  const copy = connectCopy(connector);
  const written = readDone((await cookies()).get(DONE_COOKIE)?.value);
  const tree = await tenantTree();
  // The account this browser is signed in to now, in the mode it is in now:
  // the tenant itself and its merchants.
  const ours = (t: string) => Boolean(tree && t && (t === tree.self.id || tree.children.some((c) => c.id === t)));
  // One cookie serves every Connect button and outlives a sign-out and a
  // switch to Test mode: what it says is shown only on its own system's
  // page, and a connection is said to be made only to the account it was
  // made for (attacker's pass, 2026-12-02).
  const done = written && written.c === connector && (written.result !== "connected" || ours(written.t)) ? written : null;
  if (!done) {
    return (
      <>
        <PageHeader title={`Connect ${label}`} />
        <Card>
          <CardBody>
            <p className="text-sm">Nothing to show here: this page says how a Connect button ended. Start again from Connections.</p>
            <div className="mt-4"><ButtonLink href="/integrations" variant="primary">Back</ButtonLink></div>
          </CardBody>
        </Card>
      </>
    );
  }
  const q = done;
  const back = done.back;
  const connected = q.result === "connected";
  const next = connected && tree ? await nextAfter(connector, back, done.t, tree) : null;
  const title = connected ? `${label} is connected` : q.result === "declined" ? `${label} wasn't connected` : `${label} couldn't be connected`;

  return (
    <>
      <PageHeader title={title} />
      <Card>
        <CardHeader title={connected ? "Test read" : "What happened"} />
        <CardBody>
          <p className="text-sm">
            {connected
              ? q.test === "rows"
                ? `Okwan read ${q.rows || "some"} ${q.rows === "1" ? copy.one : copy.many} from ${label} as its test. It reads only; it ${copy.cannot}.`
                : q.detail || `The connection works. ${label} returned no ${copy.many} in the window Okwan reads by default.`
              : q.result === "declined"
                ? `Access wasn't approved in ${label}, so nothing was connected.`
                : q.reason || "Something went wrong. Connect again from the same browser."}
          </p>
          {!next && (
            <div className="mt-4">
              <ButtonLink href={back} variant="primary">Back</ButtonLink>
            </div>
          )}
        </CardBody>
      </Card>
      {next && (
        <Card className="mt-6">
          <CardHeader title="What's next" />
          <CardBody>
            <p className="text-sm">{next.say}</p>
            <div className="mt-4 flex flex-wrap gap-3">
              <ButtonLink href={next.href} variant="primary">{next.label}</ButtonLink>
              <ButtonLink href={back} variant="secondary">Back</ButtonLink>
            </div>
          </CardBody>
        </Card>
      )}
    </>
  );
}

type Tree = NonNullable<Awaited<ReturnType<typeof tenantTree>>>;

/**
 * What to do after connecting a system the check reads, for the tenant the
 * connection was made for (`t`), when where Back goes agrees: the account
 * itself, or one of its merchants. Anything else, or a merchant whose
 * connections can't be read, gets no next step.
 */
async function nextAfter(connector: string, back: string, t: string, tree: Tree): Promise<NextStep | null> {
  if (!(FOLD_READS as readonly string[]).includes(connector)) return null;
  const whose = connectedFor(back);
  if (!whose) return null;
  if (whose === "self") return t === tree.self.id ? workspaceNext(tree.children.map((c) => ({ id: c.id, name: c.name }))) : null;
  if (whose.merchant !== t || !tree.children.some((c) => c.id === t)) return null;
  const [catalog, stored] = await Promise.all([connectors(), configured(t)]);
  if (!catalog.ok || !stored.ok) return null;
  return merchantNext(t, railState(catalog.data, stored.data.configured).ready, connector);
}

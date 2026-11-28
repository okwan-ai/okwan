import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { connectCopy } from "@/lib/connect-copy";
import { railLabel } from "@/lib/finding";
import { requireTenant } from "@/lib/guard";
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
  const done = readDone((await cookies()).get(DONE_COOKIE)?.value);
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
          <div className="mt-4">
            <ButtonLink href={back} variant="primary">Back</ButtonLink>
          </div>
        </CardBody>
      </Card>
    </>
  );
}

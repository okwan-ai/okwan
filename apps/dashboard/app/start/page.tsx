import Link from "next/link";
import { testMode } from "@/lib/api";
import { requireTenant } from "@/lib/guard";
import { Card } from "../_components/ui/card";
import { IconChevron } from "../_components/ui/icons";
import { PageHeader, Section } from "../_components/ui/page-header";
import { WaysIn } from "../_components/ways-in";
import { TourButton } from "../_components/welcome";

export const metadata = { title: "Get started" };

/**
 * Where a person who is lost goes: the three ways to use Okwan side by
 * side (the sample check, Test mode, live), the tour, how a check works,
 * and the first questions. It reads nothing but the account and its mode.
 */
export default async function StartPage() {
  await requireTenant();
  const testing = await testMode();
  return (
    <>
      <PageHeader
        title="Get started"
        description="Three ways to use Okwan, a tour of the dashboard, and answers to the first questions."
        actions={<TourButton />}
      />

      <Section
        title="Three ways to use Okwan"
        description={testing
          ? "You're in Test mode: made-up data in your own sandbox, nothing live."
          : "Look at a finished check, try everything in Test mode, or connect your merchants."}
      >
        <WaysIn testMode={testing} />
      </Section>

      <Section title="Take the tour" description="A minute around the dashboard: where results are, what needs you, and where to get help.">
        <Card as="div" className="flex flex-wrap items-center justify-between gap-4 px-5 py-4">
          <ol className="flex flex-wrap gap-x-5 gap-y-1 text-sm text-ink-soft" aria-label="What the tour shows">
            {["Overview", "Merchants", "Findings", "Open items", "Integrations", "Agents", "Test mode", "Ask Okwan"].map((s, i) => (
              <li key={s}><span className="font-mono text-xs text-accent">{i + 1}</span> {s}</li>
            ))}
          </ol>
          <TourButton label="Start the tour" />
        </Card>
      </Section>

      <Section title="How a check works">
        <ol className="grid gap-4 md:grid-cols-3">
          {[
            ["Okwan reads", "A merchant's Shopify orders, and the PayPal and Stripe payments for them. Read access only: Okwan never writes to a payment, commerce or bank system."],
            ["It matches", "Each order against the payments each system took for it."],
            ["It flags", "Orders collected twice, never paid or not adding up. Each stays an open item until someone decides what it means."],
          ].map(([title, text], i) => (
            <li key={title}>
              <Card as="div" className="h-full px-5 py-4">
                <p className="font-mono text-xs text-accent">{i + 1}</p>
                <h3 className="mt-1 font-bold">{title}</h3>
                <p className="mt-1 text-sm text-ink-soft">{text}</p>
              </Card>
            </li>
          ))}
        </ol>
        <p className="mt-3 text-sm text-ink-soft">
          A processor&apos;s batch report and the bank statement are checked the same way, from a merchant&apos;s Files tab.
        </p>
      </Section>

      <Section title="Common questions">
        <Card as="div" flush>
          <ul className="divide-y divide-line">
            {QUESTIONS.map(([q, a]) => (
              <li key={q}>
                <details className="group">
                  <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between gap-3 px-5 py-2 text-[15px] font-semibold hover:bg-accent-soft/40 [&::-webkit-details-marker]:hidden">
                    {q}
                    <IconChevron className="h-4 w-4 shrink-0 text-ink-soft transition-transform group-open:rotate-90" />
                  </summary>
                  <div className="px-5 pb-4 text-sm leading-relaxed text-ink-soft">{a}</div>
                </details>
              </li>
            ))}
          </ul>
        </Card>
      </Section>
    </>
  );
}

const QUESTIONS: [string, React.ReactNode][] = [
  [
    "What is the difference between the sample check and Test mode?",
    <>
      The sample check is one finished result to look at, ready in a minute. Test mode is the whole product on made-up
      data: you run the checks, decide the open items and make the keys yourself, in a sandbox of your own.
    </>,
  ],
  [
    "Can anything I do in Test mode reach a live merchant?",
    <>
      No. Test mode is a separate sandbox with its own merchants and keys. It holds no connection to a real system, and
      its keys, which start <code className="font-mono">okw_test_</code>, never reach your live account.
    </>,
  ],
  [
    "How do I switch Test mode on or off?",
    <>
      From the account menu at the top of the page (on a phone, in the menu). While it is on, a yellow bar across every
      page says so and has Leave Test mode.
    </>,
  ],
  [
    "Does Okwan change anything in my merchants' systems?",
    <>
      No. Okwan never writes to your payment, commerce or bank systems: it reads orders and payments and keeps what it
      found.{" "}
      <Link href="/settings?tab=security" className="font-medium text-accent underline underline-offset-4">How Okwan handles your data</Link>
    </>,
  ],
  [
    "Where do I get help?",
    <>
      Ask Okwan, at the top of every page, reads your account, changes nothing and explains the fix. A person at Okwan
      takes over anything it can&apos;t settle.
    </>,
  ],
];

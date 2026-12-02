import Link from "next/link";
import { Card } from "./ui/card";

/**
 * In Test mode, where the connect sheet would be: the sandbox holds no rail
 * connection (the API refuses one, okwan_vault NO_RAILS), so nothing here
 * offers to connect. It says what the sandbox reads instead (a sample
 * store: its Shopify, PayPal and Stripe as a week, okwan_recon.sample, and
 * its files), and where rails connect. `findings` and `files` link a
 * merchant's tabs, when there is a merchant.
 */
export function SandboxRails({ label, findings, files }: { label?: string; findings?: string; files?: string }) {
  return (
    <Card as="div" aria-label="Connections in Test mode" className="space-y-2 px-5 py-4 text-sm">
      <p className="font-medium">{`${label ? `${label} connects` : "Rails connect"} on your live account`}</p>
      <p className="max-w-2xl text-ink-soft">
        In Test mode a merchant reads a sample store, with nothing to connect: a week of Shopify orders and the PayPal
        and Stripe payments for them, and a processor&apos;s batch report with its bank statement as files. Every check,
        open item, key and agent works on it. Leave Test mode to connect a real system.
      </p>
      {(findings || files) && (
        <div className="flex flex-wrap gap-x-6">
          {findings && (
            <Link href={findings} className="inline-flex min-h-11 items-center font-medium underline underline-offset-4">
              Run the check →
            </Link>
          )}
          {files && (
            <Link href={files} className="inline-flex min-h-11 items-center font-medium underline underline-offset-4">
              Open the sample files →
            </Link>
          )}
        </div>
      )}
    </Card>
  );
}

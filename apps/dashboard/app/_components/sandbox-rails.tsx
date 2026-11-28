import Link from "next/link";
import { Card } from "./ui/card";

/**
 * In Test mode, where the connect sheet would be: the sandbox holds no rail
 * connection (the API refuses one, okwan_vault NO_RAILS), so nothing here
 * offers to connect. It says what the sandbox reads instead, and where rails
 * connect. `files` links a merchant's Files tab, when there is a merchant.
 */
export function SandboxRails({ label, files }: { label?: string; files?: string }) {
  return (
    <Card as="div" aria-label="Connections in Test mode" className="space-y-2 px-5 py-4 text-sm">
      <p className="font-medium">{`${label ? `${label} connects` : "Rails connect"} on your live account`}</p>
      <p className="max-w-2xl text-ink-soft">
        In Test mode a merchant reads its sample files: a processor&apos;s batch report and its bank statement. Nothing
        here connects to Shopify, PayPal, Stripe or any other system yet; connecting a rail&apos;s own test account comes
        later. Leave Test mode to connect a real one.
      </p>
      {files && (
        <Link href={files} className="inline-flex min-h-11 items-center font-medium underline underline-offset-4">
          Open the sample files →
        </Link>
      )}
    </Card>
  );
}

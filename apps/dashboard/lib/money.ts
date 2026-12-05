/**
 * Integer minor units to a display string, without passing through a
 * float: the whole and fractional parts are split with BigInt, and Intl
 * formats only the whole part (symbol and grouping).
 *
 * The exponent is okwan_core's, not Intl's. Connectors that convert a
 * decimal amount (PayPal, Shopify) build minor units with
 * okwan_core/currency.py: exponent 0 and 3 for the currencies below, 2 for
 * every other; Intl disagrees for some. This mirrors
 * ZERO_DECIMAL_CURRENCIES and THREE_DECIMAL_CURRENCIES; keep them in step
 * (three-decimal was missing here until 2026-12-05, so a Kuwaiti dinar
 * amount was drawn ten times too large). Known gap, recorded in
 * OKWAN_PROJECT.md §10 item 12: Stripe's rail amounts are Stripe's own
 * minor units, which differ from the core table for MGA (zero-decimal on
 * Stripe, two in ISO 4217).
 */
const ZERO_DECIMAL = new Set(["XOF", "XAF", "JPY", "KRW", "VND", "CLP", "ISK", "PYG", "RWF", "UGX", "VUV", "XPF", "BIF", "DJF", "GNF", "KMF"]);
const THREE_DECIMAL = new Set(["BHD", "JOD", "KWD", "OMR", "TND"]);

export function exponent(currency?: string | null): number {
  const code = (currency ?? "").toUpperCase();
  return ZERO_DECIMAL.has(code) ? 0 : THREE_DECIMAL.has(code) ? 3 : 2;
}

export function formatMinor(minor: number | null | undefined, currency?: string | null): string {
  if (minor === null || minor === undefined || !Number.isInteger(minor)) return "—";
  const code = (currency ?? "").toUpperCase();
  let whole: Intl.NumberFormat;
  const digits = exponent(code);
  try {
    whole = new Intl.NumberFormat("en-US", {
      style: "currency", currency: code, minimumFractionDigits: 0, maximumFractionDigits: 0,
    });
  } catch {
    whole = new Intl.NumberFormat("en-US");
  }
  const value = BigInt(minor);
  const abs = value < BigInt(0) ? -value : value;
  const base = BigInt(10) ** BigInt(digits);
  const frac = digits ? `.${(abs % base).toString().padStart(digits, "0")}` : "";
  const head = whole.format(abs / base);
  const tail = whole.resolvedOptions().style === "currency" || !code ? "" : ` ${code}`;
  return `${value < BigInt(0) ? "−" : ""}${head}${frac}${tail}`;
}

/** Integer minor units to a plain decimal string ("999.00", "-12.50") at
 * the API's exponent, for CSV and other machine-read output. BigInt
 * throughout, like formatMinor. */
export function minorToDecimal(minor: number | null | undefined, currency?: string | null): string {
  if (minor === null || minor === undefined || !Number.isInteger(minor)) return "";
  const digits = exponent(currency);
  const value = BigInt(minor);
  const abs = value < BigInt(0) ? -value : value;
  const base = BigInt(10) ** BigInt(digits);
  const frac = digits ? `.${(abs % base).toString().padStart(digits, "0")}` : "";
  return `${value < BigInt(0) ? "-" : ""}${(abs / base).toString()}${frac}`;
}

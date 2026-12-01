const isoClock = "(?:[01]\\d|2[0-3]):[0-5]\\d(?::[0-5]\\d(?:\\.\\d+)?)?";
const isoSourceDate = new RegExp(`^(\\d{4}-\\d{2}-\\d{2})(?:T${isoClock}(?:Z|[+-]${isoClock})?)?$`);

export function formatPublishedDate(value?: string | null): string | null {
  const date = isoSourceDate.exec(value?.trim() ?? "")?.[1];
  if (!date || date.startsWith("0000")) return null;

  // Keep the source's calendar day, including date-only values normalized to
  // Shanghai midnight. Use UTC only to reject impossible days JS may roll over.
  const check = new Date(`${date}T00:00:00Z`);
  return Number.isFinite(check.getTime()) && check.toISOString().slice(0, 10) === date ? date : null;
}

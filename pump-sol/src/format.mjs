export function formatAtomicAmount(rawAmount, decimals) {
  const raw = BigInt(rawAmount);
  const negative = raw < 0n;
  const absolute = negative ? -raw : raw;
  const sign = negative ? "-" : "";

  if (decimals === 0) {
    return `${sign}${absolute.toString()}`;
  }

  const digits = absolute.toString().padStart(decimals + 1, "0");
  const integerPart = digits.slice(0, -decimals) || "0";
  const fractionPart = digits.slice(-decimals).replace(/0+$/, "");
  return fractionPart
    ? `${sign}${integerPart}.${fractionPart}`
    : `${sign}${integerPart}`;
}

export function atomicAmountToNumber(rawAmount, decimals) {
  return Number(rawAmount) / 10 ** decimals;
}

export function formatUsd(value) {
  if (value === undefined || value === null || !Number.isFinite(value)) {
    return "价格不可用";
  }
  if (value !== 0 && Math.abs(value) < 0.01) {
    const decimals = Math.min(
      18,
      Math.max(4, Math.ceil(-Math.log10(Math.abs(value))) + 7),
    );
    return `$${value.toFixed(decimals).replace(/0+$/, "").replace(/\.$/, "")}`;
  }
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  }).format(value);
}

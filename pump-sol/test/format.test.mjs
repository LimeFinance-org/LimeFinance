import test from "node:test";
import assert from "node:assert/strict";
import {
  atomicAmountToNumber,
  formatAtomicAmount,
  formatUsd,
} from "../src/format.mjs";

test("formatAtomicAmount keeps integer precision", () => {
  assert.equal(formatAtomicAmount("0", 9), "0");
  assert.equal(formatAtomicAmount("1", 9), "0.000000001");
  assert.equal(formatAtomicAmount("1234567890", 9), "1.23456789");
  assert.equal(formatAtomicAmount("1000000", 6), "1");
});

test("atomicAmountToNumber is suitable for display values", () => {
  assert.equal(atomicAmountToNumber("2500000000", 9), 2.5);
});

test("formatUsd keeps tiny token prices visible", () => {
  assert.equal(formatUsd(3.4007523303370464e-9), "$0.0000000034007523");
  assert.equal(formatUsd(1.7895807978392005e-6), "$0.0000017895808");
});

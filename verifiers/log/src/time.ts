// SPDX-License-Identifier: Apache-2.0
// Section 7.1, `ms(t)`: a leaf's time as Unix milliseconds. `Date` is not used: it takes other
// forms, and reads the years 0 to 99 as 1900 to 1999.
import { Refused } from "./refused.js";

const FORM =
  /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{3})\+00:00$/;
const MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

const isLeap = (year: number): boolean => year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);

/** Days from 0000-01-01 to the first day of `year`. */
function daysBefore(year: number): number {
  if (year === 0) return 0;
  const last = year - 1; // the leap years of 0 to `last`, year 0 among them
  return 365 * year + Math.floor(last / 4) - Math.floor(last / 100) + Math.floor(last / 400) + 1;
}

export function ms(time: string): bigint {
  const fields = FORM.exec(time)?.slice(1).map(Number);
  if (fields === undefined) throw new Refused("time");
  const [year = 0, month = 0, day = 0, hour = 0, minute = 0, second = 0, milli = 0] = fields;
  const months = MONTH_DAYS.map((days, i) => (i === 1 && isLeap(year) ? 29 : days));
  if (month < 1 || month > 12 || day < 1 || day > (months[month - 1] ?? 0))
    throw new Refused("time");
  if (hour > 23 || minute > 59 || second > 59) throw new Refused("time");
  const inYear = months.slice(0, month - 1).reduce((sum, days) => sum + days, day - 1);
  const days = daysBefore(year) - daysBefore(1970) + inYear;
  return BigInt(days * 86_400_000 + hour * 3_600_000 + minute * 60_000 + second * 1_000 + milli);
}

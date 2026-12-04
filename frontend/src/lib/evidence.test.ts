import { describe, expect, it } from "vitest";
import { sourceState } from "./evidence";

describe("source state (Milestone 4)", () => {
  it("is available only when the API says so, or says nothing (records before the field)", () => {
    expect(sourceState("available").available).toBe(true);
    expect(sourceState(undefined).available).toBe(true);
    expect(sourceState(null).available).toBe(true);
  });

  it("names deleted, quarantined and unavailable sources and never treats an unknown state as available", () => {
    expect(sourceState("deleted")).toMatchObject({ available: false, label: "Source deleted" });
    expect(sourceState("quarantined")).toMatchObject({
      available: false,
      label: "Source quarantined",
    });
    expect(sourceState("unavailable")).toMatchObject({
      available: false,
      label: "Source unavailable",
    });
    expect(sourceState("archived")).toEqual({ available: false, label: "archived", note: null });
  });

  it("names a permanently purged source (Milestone 4.1)", () => {
    expect(sourceState("purged")).toMatchObject({
      available: false,
      label: "Source permanently deleted",
    });
    expect(sourceState("purged").note).toMatch(/permanently removed/);
  });
});

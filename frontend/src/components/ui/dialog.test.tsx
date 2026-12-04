/**
 * Milestone 6 regression: closing a dialog gives the focus back to what opened it.
 *
 * The app opens its dialogs from ordinary buttons with a controlled `open` (no Radix
 * DialogTrigger). Radix then has no trigger to return to, and the focus used to end on <body>:
 * a keyboard or screen-reader user lost their place after every dialog.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "./dialog";

function Mounted({ keepOpener = true }: { keepOpener?: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button type="button">Before</button>
      {keepOpener || !open ? (
        <button type="button" onClick={() => setOpen(true)}>
          Open
        </button>
      ) : null}
      {/* Mounted only while open, as the feature dialogs are. */}
      {open ? (
        <Dialog open onOpenChange={(next) => (next ? undefined : setOpen(false))}>
          <DialogContent>
            <DialogTitle>Title</DialogTitle>
            <DialogDescription>Description</DialogDescription>
            <input aria-label="Field" />
          </DialogContent>
        </Dialog>
      ) : null}
    </div>
  );
}

function Controlled() {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button type="button" onClick={() => setOpen(true)}>
        Open
      </button>
      {/* Always mounted, opened by state. */}
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogTitle>Title</DialogTitle>
          <DialogDescription>Description</DialogDescription>
        </DialogContent>
      </Dialog>
    </div>
  );
}

describe("Dialog focus", () => {
  it("returns the focus to the opening button after Escape (dialog mounted while open)", async () => {
    const user = userEvent.setup();
    render(<Mounted />);
    const opener = screen.getByRole("button", { name: "Open" });
    opener.focus();
    await user.keyboard("{Enter}");
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(opener).toHaveFocus());
  });

  it("returns the focus after the Close button (dialog always mounted, opened by state)", async () => {
    const user = userEvent.setup();
    render(<Controlled />);
    const opener = screen.getByRole("button", { name: "Open" });
    await user.click(opener);
    await screen.findByRole("dialog");
    await user.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(opener).toHaveFocus());
  });

  it("opens a second time with the focus inside, and returns it again", async () => {
    const user = userEvent.setup();
    render(<Controlled />);
    const opener = screen.getByRole("button", { name: "Open" });
    for (let round = 0; round < 2; round += 1) {
      await user.click(opener);
      const dialog = await screen.findByRole("dialog");
      await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
      await user.keyboard("{Escape}");
      await waitFor(() => expect(opener).toHaveFocus());
    }
  });

  it("does not throw or steal the focus when the opener is gone", async () => {
    const user = userEvent.setup();
    render(<Mounted keepOpener={false} />);
    await user.click(screen.getByRole("button", { name: "Open" }));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The opener was removed while the dialog was open: nothing detached is focused.
    expect(document.activeElement?.isConnected ?? true).toBe(true);
  });
});

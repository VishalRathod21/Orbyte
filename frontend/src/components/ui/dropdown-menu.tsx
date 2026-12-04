import * as Menu from "@radix-ui/react-dropdown-menu";
import { Check } from "lucide-react";
import {
  forwardRef,
  type ComponentPropsWithoutRef,
  type ElementRef,
  type HTMLAttributes,
} from "react";
import { cn } from "@/lib/cn";

// design-system.md, Dropdowns: Radix menus, 32 px items, keyboard navigation and type-ahead,
// shortcut hints on the right, destructive items last after a separator.
/**
 * Non-modal: a modal Radix menu sets aria-hidden on the rest of the page while focusable elements
 * remain inside it (axe "aria-hidden-focus"). Focus still moves into the menu, arrow keys and
 * Escape work, and an outside click closes it.
 */
export function DropdownMenu(props: ComponentPropsWithoutRef<typeof Menu.Root>) {
  return <Menu.Root modal={false} {...props} />;
}
export const DropdownMenuTrigger = Menu.Trigger;
export const DropdownMenuGroup = Menu.Group;
export const DropdownMenuRadioGroup = Menu.RadioGroup;

export const DropdownMenuContent = forwardRef<
  ElementRef<typeof Menu.Content>,
  ComponentPropsWithoutRef<typeof Menu.Content>
>(({ className, sideOffset = 6, ...props }, ref) => (
  <Menu.Portal>
    <Menu.Content
      ref={ref}
      sideOffset={sideOffset}
      // Stay 8 px inside the viewport on every side, on any screen.
      collisionPadding={8}
      className={cn(
        "nx-menu z-50 max-h-[var(--radix-dropdown-menu-content-available-height)] min-w-[220px] overflow-y-auto rounded-lg border border-border bg-surface-raised p-1.5 text-fg shadow-float",
        className,
      )}
      {...props}
    />
  </Menu.Portal>
));
DropdownMenuContent.displayName = "DropdownMenuContent";

const itemClass =
  "relative flex h-8 cursor-default select-none items-center gap-2.5 rounded px-2.5 text-body text-fg-muted outline-none transition-colors data-[disabled]:pointer-events-none data-[highlighted]:bg-surface-hover data-[highlighted]:text-fg data-[highlighted]:shadow-[inset_2px_0_0_rgb(var(--accent))] data-[disabled]:opacity-40 [&_svg]:size-4 [&_svg]:shrink-0";

export const DropdownMenuItem = forwardRef<
  ElementRef<typeof Menu.Item>,
  ComponentPropsWithoutRef<typeof Menu.Item> & { destructive?: boolean }
>(({ className, destructive, ...props }, ref) => (
  <Menu.Item
    ref={ref}
    className={cn(
      itemClass,
      destructive &&
        "text-danger data-[highlighted]:bg-danger/10 data-[highlighted]:text-danger data-[highlighted]:shadow-[inset_2px_0_0_rgb(var(--danger))]",
      className,
    )}
    {...props}
  />
));
DropdownMenuItem.displayName = "DropdownMenuItem";

export const DropdownMenuRadioItem = forwardRef<
  ElementRef<typeof Menu.RadioItem>,
  ComponentPropsWithoutRef<typeof Menu.RadioItem>
>(({ className, children, ...props }, ref) => (
  <Menu.RadioItem ref={ref} className={cn(itemClass, "pl-8", className)} {...props}>
    <span className="absolute left-2 flex size-4 items-center justify-center">
      <Menu.ItemIndicator>
        <Check aria-hidden="true" />
      </Menu.ItemIndicator>
    </span>
    {children}
  </Menu.RadioItem>
));
DropdownMenuRadioItem.displayName = "DropdownMenuRadioItem";

export function DropdownMenuLabel({
  className,
  ...props
}: ComponentPropsWithoutRef<typeof Menu.Label>) {
  return <Menu.Label className={cn("label px-2.5 pb-1.5 pt-2", className)} {...props} />;
}

export function DropdownMenuSeparator({
  className,
  ...props
}: ComponentPropsWithoutRef<typeof Menu.Separator>) {
  return <Menu.Separator className={cn("-mx-1.5 my-1.5 h-px bg-border", className)} {...props} />;
}

export function DropdownMenuShortcut({ className, ...props }: HTMLAttributes<HTMLSpanElement>) {
  return (
    <span className={cn("ml-auto font-mono text-caption text-fg-subtle", className)} {...props} />
  );
}

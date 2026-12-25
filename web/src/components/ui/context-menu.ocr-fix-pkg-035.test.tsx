import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuLabel,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "./context-menu";

afterEach(() => cleanup());

function openMenu(children: React.ReactNode) {
  render(
    <ContextMenu>
      <ContextMenuTrigger>open</ContextMenuTrigger>
      <ContextMenuContent>{children}</ContextMenuContent>
    </ContextMenu>,
  );
  fireEvent.contextMenu(screen.getByText("open"));
}

describe("ContextMenu OCR fixes (pkg_035)", () => {
  it("omits data-inset for inset={false} and keeps it for inset={true}", () => {
    openMenu(
      <>
        <ContextMenuLabel inset={false}>label-false</ContextMenuLabel>
        <ContextMenuLabel inset>label-true</ContextMenuLabel>
        <ContextMenuLabel>label-plain</ContextMenuLabel>
        <ContextMenuItem inset={false}>item-false</ContextMenuItem>
        <ContextMenuItem inset>item-true</ContextMenuItem>
        <ContextMenuItem>item-plain</ContextMenuItem>
        <ContextMenuSub>
          <ContextMenuSubTrigger inset={false}>sub-false</ContextMenuSubTrigger>
          <ContextMenuSubTrigger inset>sub-true</ContextMenuSubTrigger>
          <ContextMenuSubTrigger>sub-plain</ContextMenuSubTrigger>
        </ContextMenuSub>
      </>,
    );

    for (const label of [
      "label-false",
      "label-plain",
      "item-false",
      "item-plain",
      "sub-false",
      "sub-plain",
    ]) {
      expect(screen.getByText(label).hasAttribute("data-inset")).toBe(false);
    }
    for (const label of ["label-true", "item-true", "sub-true"]) {
      expect(screen.getByText(label).getAttribute("data-inset")).toBe("true");
    }
  });

  it("applies disabled styles to a disabled SubTrigger", () => {
    openMenu(
      <ContextMenuSub>
        <ContextMenuSubTrigger disabled>sub-disabled</ContextMenuSubTrigger>
        <ContextMenuSubTrigger>sub-enabled</ContextMenuSubTrigger>
      </ContextMenuSub>,
    );

    const disabled = screen.getByText("sub-disabled");
    expect(disabled.hasAttribute("data-disabled")).toBe(true);
    expect(disabled.className).toContain("data-[disabled]:pointer-events-none");
    expect(disabled.className).toContain("data-[disabled]:opacity-50");
  });

  it("constrains SubContent height and allows vertical scrolling", () => {
    openMenu(
      <ContextMenuSub open>
        <ContextMenuSubTrigger>sub</ContextMenuSubTrigger>
        <ContextMenuSubContent>
          <ContextMenuItem>sub-item</ContextMenuItem>
        </ContextMenuSubContent>
      </ContextMenuSub>,
    );

    const subItem = screen.getByText("sub-item");
    const subContent = subItem.closest("[data-slot='context-menu-sub-content']");
    expect(subContent).not.toBeNull();
    const className = subContent?.getAttribute("class") ?? "";
    expect(className).toContain("max-h-(--radix-context-menu-content-available-height)");
    expect(className).toContain("overflow-y-auto");
    expect(className).not.toContain("overflow-hidden");
  });
});

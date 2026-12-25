import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "./dropdown-menu";

afterEach(() => cleanup());

describe("DropdownMenu data-inset (OCR low)", () => {
  it("omits data-inset for inset={false} and omitted inset, sets it for inset={true}", () => {
    render(
      <DropdownMenu open>
        <DropdownMenuTrigger>open</DropdownMenuTrigger>
        <DropdownMenuContent>
          <DropdownMenuLabel inset={false}>label-false</DropdownMenuLabel>
          <DropdownMenuLabel inset>label-true</DropdownMenuLabel>
          <DropdownMenuLabel>label-plain</DropdownMenuLabel>
          <DropdownMenuItem inset={false}>item-false</DropdownMenuItem>
          <DropdownMenuItem inset>item-true</DropdownMenuItem>
          <DropdownMenuItem>item-plain</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger inset={false}>sub-false</DropdownMenuSubTrigger>
            <DropdownMenuSubTrigger inset>sub-true</DropdownMenuSubTrigger>
            <DropdownMenuSubTrigger>sub-plain</DropdownMenuSubTrigger>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>,
    );

    for (const label of ["label-false", "label-plain", "item-false", "item-plain", "sub-false", "sub-plain"]) {
      expect(screen.getByText(label).hasAttribute("data-inset")).toBe(false);
    }
    for (const label of ["label-true", "item-true", "sub-true"]) {
      expect(screen.getByText(label).getAttribute("data-inset")).toBe("true");
    }
  });
});

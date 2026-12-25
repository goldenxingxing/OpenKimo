import { Toaster as Sonner, toast } from "sonner";

import { useTheme } from "@/hooks/use-theme";

type ToasterProps = React.ComponentProps<typeof Sonner>;

// Error toasts must not auto-dismiss: keep them visible until the user
// explicitly closes them via the close button.
type PatchedToastError = typeof toast.error & { __kimoPatched?: boolean };

if (!(toast.error as PatchedToastError).__kimoPatched) {
  const originalToastError = toast.error.bind(toast);
  toast.error = ((message: Parameters<typeof toast.error>[0], options?: Parameters<typeof toast.error>[1]) =>
    originalToastError(message, {
      ...options,
      duration: Number.POSITIVE_INFINITY,
      closeButton: true,
    })) as typeof toast.error;
  (toast.error as PatchedToastError).__kimoPatched = true;
}

const Toaster = ({ ...props }: ToasterProps) => {
  // Sonner defaults to its light palette; without this the toasts stay light
  // while the rest of the app is dark.
  const { theme } = useTheme();

  return (
    <Sonner
      theme={theme}
      className="toaster group"
      toastOptions={{
        classNames: {
          toast:
            "group toast group-[.toaster]:bg-card group-[.toaster]:text-foreground group-[.toaster]:border-border group-[.toaster]:shadow-lg",
          description: "group-[.toast]:text-muted-foreground",
          actionButton:
            "group-[.toast]:bg-primary group-[.toast]:text-primary-foreground",
          cancelButton:
            "group-[.toast]:bg-muted group-[.toast]:text-muted-foreground",
          error:
            "group-[.toaster]:bg-destructive group-[.toaster]:text-destructive-foreground group-[.toaster]:border-destructive/50",
          success:
            "group-[.toaster]:bg-success group-[.toaster]:text-success-foreground group-[.toaster]:border-success/50",
          warning:
            "group-[.toaster]:bg-warning group-[.toaster]:text-warning-foreground group-[.toaster]:border-warning/50",
          info: "group-[.toaster]:bg-info group-[.toaster]:text-info-foreground group-[.toaster]:border-info/50",
        },
      }}
      {...props}
    />
  );
};

export { Toaster };

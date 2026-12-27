import { DiffEditor, type DiffOnMount } from "@monaco-editor/react";
import { useEffect, useRef, type ComponentProps } from "react";

// Monaco's diff view. The React wrapper disposes the two texts before the view
// that shows them when it's closed, which Monaco reports as an error, so they're
// kept and disposed here afterwards.
export function TextDiff({ options, ...props }: ComponentProps<typeof DiffEditor>) {
  const models = useRef<{ dispose: () => void }[]>([]);
  useEffect(
    () => () => {
      const old = models.current;
      setTimeout(() => old.forEach((m) => m.dispose()), 0);
    },
    [],
  );
  const onMount: DiffOnMount = (editor) => {
    const m = editor.getModel();
    if (m) models.current = [m.original, m.modified];
  };
  return (
    <DiffEditor
      {...props}
      keepCurrentOriginalModel
      keepCurrentModifiedModel
      onMount={onMount}
      options={{
        readOnly: true,
        renderSideBySide: true,
        minimap: { enabled: false },
        fontSize: 12,
        automaticLayout: true,
        scrollBeyondLastLine: false,
        ...options,
      }}
    />
  );
}

import { useEffect, useId, useRef, type PropsWithChildren } from 'react';
type Props = PropsWithChildren<{ title: string; onDismiss: () => void; className?: string }>;
export function Modal({ title, children, onDismiss, className = '' }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog ref={ref} className={`modal ${className}`} aria-labelledby={titleId}
    onCancel={e => { e.preventDefault(); onDismiss(); }}>
    <h2 id={titleId}>{title}</h2>{children}
  </dialog>;
}

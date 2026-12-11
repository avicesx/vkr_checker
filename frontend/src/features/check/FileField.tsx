import { useId, useState } from 'react';
import { MAX_FILE_LABEL, validateFile } from './model';
type Props = { label: string; file: File | null; disabled: boolean; kind?: 'thesis' | 'guidelines'; onChange: (file: File | null) => void; onValidityChange: (invalid: boolean) => void; onError: (message: string) => void };
export function FileField({ label, file, disabled, kind = 'thesis', onChange, onValidityChange, onError }: Props) {
  const id = useId();
  const [error, setError] = useState('');
  const [dragging, setDragging] = useState(false);
  function accept(files: File[]) {
    if (disabled || !files.length) return;
    const message = files.length > 1 ? 'Выберите один файл.' : validateFile(files[0], kind);
    setError(message ?? ''); onValidityChange(Boolean(message));
    onChange(message ? null : files[0]);
    if (message) onError(message);
  }
  return <div>
    <div className={`file-row ${dragging ? 'dragging' : ''}`}
      onDragOver={e => { e.preventDefault(); if (!disabled) setDragging(true); }}
      onDragLeave={() => setDragging(false)} onDrop={e => { e.preventDefault(); setDragging(false); accept(Array.from(e.dataTransfer.files)); }}>
      <label className="file-label" htmlFor={id} title={file?.name}><span className="file-label-text">{file?.name || label}</span><span className="sr-only"> (обязательно)</span></label>
      <span className="file-picker" aria-hidden="true"><img src="/assets/add-document.png" alt=""/></span>
      <input className="file-input" id={id} type="file" accept={kind === 'guidelines' ? '.docx,.pdf' : '.docx'} disabled={disabled}
        aria-label={label} aria-invalid={Boolean(error)} aria-describedby={`${id}-hint`}
        onChange={e => { accept(Array.from(e.target.files ?? [])); e.target.value = ''; }} />
    </div>
    <span id={`${id}-hint`} className="sr-only">{kind === 'guidelines' ? 'DOCX или PDF' : 'Word .docx'}, до {MAX_FILE_LABEL}. Обязательный файл.</span>
    {file && <div className="file-meta"><span>{(file.size / 1024 / 1024).toFixed(2)} МБ</span><button type="button" className="text-button" disabled={disabled} onClick={() => { onChange(null); setError(''); onValidityChange(false); }}>Удалить</button></div>}
    {error && <p className="field-error" role="alert">{error}</p>}
  </div>;
}

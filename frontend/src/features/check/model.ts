export const MAX_FILE_BYTES = 20 * 1024 * 1024;
export const MAX_FILE_LABEL = '20 МБ';
export type Selection = { universityId: string; departmentId: string; programId: string };
export type CheckInput = Selection & { thesis: File; guidelines: File };
export type Stage = 'uploading' | 'uploaded' | 'queued' | 'processing' | 'completed';
export type CheckResult = { id: string; message: string };
export function validateFile(file: File, kind: 'thesis' | 'guidelines' = 'thesis'): string | undefined {
  const isPdf = /\.pdf$/i.test(file.name);
  if (!/\.docx$/i.test(file.name) && !(kind === 'guidelines' && isPdf)) return kind === 'guidelines' ? 'Выберите методичку .docx или .pdf.' : 'Выберите документ Word в формате .docx.';
  if (file.size === 0) return 'Файл пустой. Выберите другой документ.';
  if (file.size > MAX_FILE_BYTES) return `Размер файла превышает ${MAX_FILE_LABEL}.`;
  const types = isPdf ? ['application/pdf', 'application/octet-stream'] : ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'application/octet-stream', 'application/zip'];
  if (file.type && !types.includes(file.type)) return 'Тип файла не соответствует его расширению.';
}

import type { CheckStatus } from '../../entities/check/types';
import type { CheckInput } from './model';
export function buildCheckForm(input: CheckInput) {
  const body = new FormData();
  body.set('thesis', input.thesis); body.set('guidelines', input.guidelines);
  return body;
}
export function presentCheck(data: CheckStatus, mock: boolean) {
  const common = { id: data.id, createdAt: data.created_at, progress: mock ? data.progress : undefined };
  if (data.status === 'failed') return { ...common, status: 'error' as const, stage: 'processing' as const, error: data.message || 'Проверка завершилась ошибкой. Подробности недоступны.' };
  if (data.status === 'completed') return { ...common, status: 'success' as const, stage: 'completed' as const, result: { id: data.id, message: mock ? data.message || 'Тестовая проверка завершена.' : 'Проверка завершена. Отчёт и файлы для скачивания пока недоступны.' } };
  return { ...common, status: 'waiting' as const, stage: data.status };
}
export function stageLabel(stage: string) {
  return ({ uploaded: 'Файлы загружены', queued: 'В очереди на проверку', processing: 'Проверка документа', completed: 'Проверка завершена' } as Record<string, string>)[stage] || 'Загрузка файлов';
}

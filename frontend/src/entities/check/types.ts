export type CheckStatus = {
  id: string;
  status: 'uploaded' | 'queued' | 'processing' | 'completed' | 'failed';
  created_at: string;
  progress?: number;
  message?: string;
};

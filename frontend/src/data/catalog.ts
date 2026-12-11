import type { University } from '../entities/university/types';
export const universities: University[] = [
  { id: 'urfu', name: 'Уральский федеральный университет', departments: [
    { id: 'software', name: 'Кафедра программной инженерии', programs: [
      { id: '09.03.04', name: '09.03.04 — Программная инженерия' },
      { id: '09.03.01', name: '09.03.01 — Информатика и вычислительная техника' },
    ] },
    { id: 'economics', name: 'Кафедра экономики', programs: [{ id: '38.03.01', name: '38.03.01 — Экономика' }] },
  ] },
  { id: 'uspu', name: 'Уральский государственный педагогический университет', departments: [
    { id: 'education', name: 'Кафедра педагогики', programs: [{ id: '44.03.01', name: '44.03.01 — Педагогическое образование' }] },
  ] },
];

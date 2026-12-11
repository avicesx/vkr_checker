export type Program = { id: string; name: string };
export type Department = { id: string; name: string; programs: Program[] };
export type University = { id: string; name: string; departments: Department[] };

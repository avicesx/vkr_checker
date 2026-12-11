import { useState } from 'react';
import { Modal } from '../../shared/Modal';
import { useGetUniversitiesQuery } from '../../entities/university/api';
import { isMockApi } from '../../shared/api/baseApi';
import { SelectField } from '../../shared/SelectField';
import { FileField } from './FileField';
import { useCheck } from './useCheck';
import { stageLabel } from './submission';
import type { Selection } from './model';

export function CheckPage() {
  const [fileError, setFileError] = useState('');
  const [selection, setSelection] = useState<Selection>({ universityId: '', departmentId: '', programId: '' });
  const [thesis, setThesis] = useState<File | null>(null);
  const [guidelines, setGuidelines] = useState<File | null>(null);
  const [invalidThesis, setInvalidThesis] = useState(false);
  const [invalidGuidelines, setInvalidGuidelines] = useState(false);
  const [simulateError, setSimulateError] = useState(false);
  const { state, start, reset, refresh, watching, toggleWatching, refreshing } = useCheck(simulateError);
  const { data: universities = [], isLoading: catalogLoading, isError: catalogError, refetch } = useGetUniversitiesQuery();
  const busy = state.status === 'running';
  const university = universities.find(item => item.id === selection.universityId);
  const department = university?.departments.find(item => item.id === selection.departmentId);
  const ready = Boolean(department?.programs.some(item => item.id === selection.programId) && thesis && guidelines && !invalidThesis && !invalidGuidelines && !catalogError && !catalogLoading);
  function update(next: Selection) { reset(); setSelection(next); }
  return <div className="page">
    <header className="hero">
      <div className="brand"><span className="brand-mark" aria-hidden="true"/><h1>Нормоконтроль</h1></div>
      <p>С нами всё просто. Отправь файл и получи разбор в считанные секунды</p>
    </header>
    <main>
      <section className="instructions inner" aria-labelledby="instructions-title">
        <h2 id="instructions-title">Инструкция:</h2>
        <ol className="steps">
          <li className="step"><strong>1 ШАГ</strong><p>Выбери свой ВУЗ, кафедру и направление.</p><img src="/assets/choices.png" alt=""/></li>
          <li className="step"><strong>2 ШАГ</strong><p>Добавь документ в формате .docx и методичку</p><img src="/assets/add-document.png" alt=""/></li>
          <li className="step"><strong>3 ШАГ</strong><p>Скачивай полученный файл с рецензией и нарушениями</p><img src="/assets/download-cloud.png" alt=""/></li>
        </ol>
      </section>
      <form className="document-form" onSubmit={e => {
        e.preventDefault();
        if (ready && thesis && guidelines && !busy) void start({ ...selection, thesis, guidelines });
      }}>
        <h2 className="section-title">Подготовь свой документ</h2>
        <div className="inner">
          <p className="form-hint">Пишите название полностью, например:<br/>Уральский федеральный университет имени первого Президента России Б. Н. Ельцина</p>
          <p className="catalog-note">ВКР — DOCX, методичка — DOCX или PDF. Оба файла обязательны, до 20 МБ каждый. Выбор вуза и направления пока не влияет на проверку. Требования определяются загруженной методичкой.</p>
          <fieldset disabled={busy}>
            <legend className="sr-only">Вуз и документы для проверки</legend>
            <div className="form-fields">
              {catalogLoading && <p role="status">Загружаем список вузов…</p>}
              <SelectField id="university" label="Вуз" value={selection.universityId} placeholder="ВУЗ..." disabled={catalogLoading || catalogError} options={universities} onChange={universityId => update({ universityId, departmentId: '', programId: '' })}/>
              <SelectField id="department" label="Кафедра" value={selection.departmentId} placeholder="Кафедра..." disabled={!university || catalogError} options={university?.departments ?? []} onChange={departmentId => update({ ...selection, departmentId, programId: '' })}/>
              <SelectField id="program" label="Направление" value={selection.programId} placeholder="Направление..." disabled={!department || catalogError} options={department?.programs ?? []} onChange={programId => update({ ...selection, programId })}/>
              {catalogError && <p role="alert">Не удалось загрузить список вузов. <button className="text-button" type="button" onClick={() => void refetch()}>Повторить загрузку</button></p>}
              <FileField label="Методичка (DOCX или PDF)" kind="guidelines" file={guidelines} disabled={busy} onError={setFileError} onChange={file => { reset(); setGuidelines(file); }} onValidityChange={setInvalidGuidelines}/>
              <FileField label="Документ для проверки" file={thesis} disabled={busy} onError={setFileError} onChange={file => { reset(); setThesis(file); }} onValidityChange={setInvalidThesis}/>
            </div>
          </fieldset>
          {state.status !== 'success' && state.status !== 'waiting' && !state.id && <button className="submit" type="submit" disabled={!ready || busy}>{state.status === 'error' ? 'Повторить проверку' : 'Начать проверку'}</button>}
        </div>
      </form>
      {(state.status === 'waiting' || (state.status === 'error' && state.id)) && <section className="status-panel inner" aria-labelledby="status-title">
        <h2 id="status-title">{state.status === 'error' ? 'Ошибка проверки' : stageLabel(state.stage)}</h2>
        <p>Номер проверки: <code>{state.id}</code></p>
        {state.createdAt && <p>Создана: {new Date(state.createdAt).toLocaleString('ru-RU')}</p>}
        <p role="status">{state.status === 'error' ? state.error : state.stage === 'uploaded' ? 'Файлы сохранены. Обработка документов пока недоступна.' : state.stage === 'queued' ? 'Документы ожидают проверки.' : 'Документ обрабатывается. Процент выполнения недоступен.'}</p>
        {isMockApi && state.progress !== undefined && <progress max="100" value={state.progress} aria-label="Прогресс проверки"/>}
        <p>{watching && state.status === 'waiting' ? 'Статус обновляется автоматически.' : 'Автообновление приостановлено.'}</p>
        <div className="status-actions"><button className="button" type="button" disabled={refreshing} onClick={refresh}>Обновить статус</button><button type="button" className="text-button" onClick={toggleWatching}>{watching ? 'Остановить автообновление' : 'Включить автообновление'}</button><button className="text-button" type="button" onClick={reset}>Новая загрузка</button></div>
      </section>}
      {state.status === 'success' && <section className="result" aria-labelledby="result-title">
        <h2 id="result-title" className="section-title">Результат проверки</h2>
        <div className="inner result-content">
          <div className="result-downloads">
            {['Файл с рецензией', 'Файл с нарушениями'].map(label => <button key={label} type="button" className="download-row" disabled title="Скачивание отчёта пока недоступно">{label}<span className="file-picker"><img src="/assets/download.png" alt=""/></span></button>)}
          </div>
          <p className="result-note" role="status">{state.result?.message}</p>
          <details><summary>Предпросмотр</summary><p>Предпросмотр отчёта пока недоступен.</p></details>
          <button type="button" className="button" onClick={reset}>Новая проверка</button>
        </div>
      </section>}
      {import.meta.env.DEV && isMockApi && <details className="demo inner">
        <summary>Тестирование</summary>
        <p>Тестовый режим без отправки файлов. ВКР — DOCX, методичка — DOCX/PDF; до 20 МБ каждый.</p>
        <label><input type="checkbox" checked={simulateError} disabled={busy} onChange={e => { reset(); setSimulateError(e.target.checked); }}/> Имитировать ошибку сервиса</label>
      </details>}
    </main>
    {busy && <Modal title={'Загрузка...'} onDismiss={reset} className="progress-modal">
      <div role="status"><span className="progress-percent">Загрузка файлов</span><progress max="100" value={undefined} aria-label="Прогресс проверки"/></div>
      <button type="button" className="text-button cancel" onClick={reset}>Отменить проверку</button>
    </Modal>}
    {state.status === 'error' && !state.id && <Modal title="Ошибка проверки" onDismiss={reset}>
      <p role="alert">{state.error}</p><p>Попробуйте ещё раз или замените файл.</p><button className="button" type="button" onClick={reset}>Ок</button>
    </Modal>}
    {fileError && <Modal title={fileError.includes('Размер') ? 'Ошибка размера' : 'Ошибка файла'} onDismiss={() => setFileError('')}>
      <p>{fileError}</p><button className="button" type="button" onClick={() => setFileError('')}>Ок</button>
    </Modal>}
  </div>;
}

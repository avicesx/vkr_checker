type Props = {
  id: string; label: string; value: string; placeholder: string; disabled?: boolean;
  options: readonly { id: string; name: string }[]; onChange: (value: string) => void;
};
export function SelectField({ id, label, options, onChange, placeholder, ...props }: Props) {
  return <div className="select-field"><label className="sr-only" htmlFor={id}>{label}</label>
    <select className={props.value ? '' : 'placeholder'} id={id} required {...props} onChange={e => onChange(e.target.value)}>
      <option value="">{placeholder}</option>
      {options.map(option => <option key={option.id} value={option.id}>{option.name}</option>)}
    </select></div>;
}

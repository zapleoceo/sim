import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { LifeLocation, Outfit } from '@/lib/types';
import { newOutfit } from './life-logic';
import { RowsEditor, type Column } from './rows-editor';

const LOCATION_FIELDS: readonly { key: keyof LifeLocation; label: string; placeholder: string; max: number }[] = [
  { key: 'city', label: 'Город', placeholder: 'Нячанг', max: 120 },
  { key: 'country', label: 'Страна', placeholder: 'Вьетнам', max: 120 },
  { key: 'climate', label: 'Климат', placeholder: 'жарко круглый год, сезон дождей октябрь–декабрь', max: 300 },
];

const OUTFIT_COLUMNS: Column<Outfit>[] = [
  { key: 'name', label: 'Образ', kind: 'text', width: 'minmax(8rem,1fr)' },
  { key: 'outfit', label: 'Что надето', kind: 'textarea', width: 'minmax(16rem,3fr)' },
  { key: 'occasions', label: 'Где и когда', kind: 'textarea', width: 'minmax(10rem,1.5fr)' },
];

/** Where she lives: the planner's climate and holidays come from it (docs/persona-life.md). */
export function LocationEditor({ location, onChange }: { location: LifeLocation; onChange: (location: LifeLocation) => void }) {
  return (
    <section className="flex flex-col gap-3" aria-label="Место">
      <p className="text-sm text-muted-foreground">
        По месту план дня берёт погоду и праздники: климат вместо «зимы» по календарю, праздники страны (есть Германия и Вьетнам).
        Пусто — как раньше: Германия, времена года севера.
      </p>
      <div className="grid gap-3 md:grid-cols-3">
        {LOCATION_FIELDS.map(({ key, label, placeholder, max }) => (
          <div key={key} className="flex flex-col gap-1.5">
            <Label htmlFor={`location-${key}`}>{label}</Label>
            <Input
              id={`location-${key}`}
              maxLength={max}
              placeholder={placeholder}
              value={location[key]}
              onChange={(e) => onChange({ ...location, [key]: e.target.value })}
            />
          </div>
        ))}
      </div>
    </section>
  );
}

/** Her real looks: the planner dresses her only in these, word for word; photos wear exactly that. */
export function WardrobeEditor({ wardrobe, onChange }: { wardrobe: Outfit[]; onChange: (wardrobe: Outfit[]) => void }) {
  const withPhoto = wardrobe.filter((item) => item.media_id !== null && item.media_id !== undefined).length;
  return (
    <section className="flex flex-col gap-3" aria-label="Гардероб">
      <p className="text-sm text-muted-foreground">
        План дня одевает персонажа только в эти образы, дословно, а фото и видео берут одежду из плана. Пишите всё, что видно:
        вещи, цвета, обувь, очки, сумку. Пустой гардероб — одежду придумывает план дня.
      </p>
      {wardrobe.length > 0 && (
        <p className="text-sm text-muted-foreground">
          С фото: {withPhoto} из {wardrobe.length}. Фото образа лежит в медиатеке и уходит в генерацию вместе с лицом — одежда,
          обувь, очки и сумка берутся с него.
        </p>
      )}
      <RowsEditor title="Гардероб" rows={wardrobe} columns={OUTFIT_COLUMNS} onChange={onChange}
        newRow={newOutfit} addLabel="Добавить образ" emptyText="Образов нет." />
    </section>
  );
}

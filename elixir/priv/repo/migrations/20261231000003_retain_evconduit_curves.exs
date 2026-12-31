defmodule TeslaMate.Repo.Migrations.RetainEvconduitCurves do
  use Ecto.Migration

  def up do
    execute """
    CREATE TABLE xpengmate_evconduit_curve (
      charging_process_id integer PRIMARY KEY REFERENCES charging_processes(id) ON DELETE CASCADE,
      source text NOT NULL CHECK (source IN ('api', 'supabase')),
      samples jsonb NOT NULL CHECK (jsonb_typeof(samples) = 'object')
    )
    """
  end

  def down do
    execute """
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM xpengmate_evconduit_curve) THEN
        RAISE EXCEPTION 'archive and clear EVConduit raw curves before rollback';
      END IF;
    END $$
    """
    drop table(:xpengmate_evconduit_curve)
  end
end

import { getPool } from '../db/client';

// A restore is not proven by RDS status alone. Query only table existence and
// aggregate counts; no addresses, token hashes or registration data enter logs.
const main = async () => {
  const pool = await getPool();
  try {
    const result = await pool.query(`select
      (select count(*)::int from marshal_person) as helpers,
      (select count(*)::int from marshal_event_participation) as helper_participations,
      (select count(*)::int from marshal_day_assignment) as helper_day_assignments,
      (select count(*)::int from marshal_helper_area) as helper_areas,
      (select count(*)::int from marshal_area_shift) as helper_shifts,
      (select count(*)::int from marshal_shift_assignment) as helper_shift_assignments,
      (select count(*)::int from marshal_area_assignment) as helper_area_assignments,
      (select count(*)::int from event) as events,
      (select count(*)::int from entry) as entries,
      (select count(*)::int from newsletter_subscriber) as newsletter_subscribers,
      (select count(*)::int from newsletter_consent_event) as newsletter_consent_events`);
    console.log(JSON.stringify(result.rows[0]));
  } finally {
    await pool.end();
  }
};

main().catch((error) => {
  console.error('Restore query failed', error instanceof Error ? error.name : 'unknown');
  process.exitCode = 1;
});

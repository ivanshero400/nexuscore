package identity

import (
	"fmt"
	"testing"
	"time"
)

func TestAccountRoleMigrationAndGrants(t *testing.T) {
	db, _ := identityDB(t)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()

	// Model an already-provisioned project whose verified user predates this platform migration.
	if _, err = tx.Exec(`DROP TABLE nexus.auth_user_roles,nexus.auth_role_reviews;
		WITH existing AS (INSERT INTO nexus.auth_users(email) VALUES('member@example.test') RETURNING id)
		INSERT INTO nexus.auth_sessions(digest,user_id,expires_at)
			SELECT decode('01','hex'),id,now()+interval '1 hour' FROM existing`); err != nil {
		t.Fatal(err)
	}
	runtime := fmt.Sprintf("runtime_roles_test_%d", time.Now().UnixNano())
	migrator := fmt.Sprintf("migrator_roles_test_%d", time.Now().UnixNano())
	// Creating the test roles in this transaction keeps them local to this test run.
	for _, stmt := range []string{"CREATE ROLE " + runtime, "CREATE ROLE " + migrator, MigrationSQL, Grants(runtime, migrator)} {
		if _, err = tx.Exec(stmt); err != nil {
			t.Fatal(err)
		}
	}
	var preserved, runtimeReadOnly, migratorScoped bool
	err = tx.QueryRow(`SELECT
		EXISTS(SELECT FROM nexus.auth_sessions s JOIN nexus.auth_users u ON s.user_id=u.id WHERE u.email='member@example.test')
			AND NOT EXISTS(SELECT FROM nexus.auth_user_roles)
			AND NOT EXISTS(SELECT FROM nexus.auth_role_reviews),
		has_table_privilege($1,'nexus.auth_user_roles','SELECT')
			AND NOT has_any_column_privilege($1,'nexus.auth_user_roles','UPDATE')
			AND NOT has_any_column_privilege($1,'nexus.auth_user_roles','INSERT')
			AND NOT has_table_privilege($1,'nexus.auth_user_roles','DELETE,TRUNCATE')
			AND has_table_privilege($1,'nexus.auth_role_reviews','SELECT')
			AND NOT has_any_column_privilege($1,'nexus.auth_role_reviews','UPDATE,INSERT')
			AND NOT has_table_privilege($1,'nexus.auth_role_reviews','DELETE,TRUNCATE'),
		has_table_privilege($2,'nexus.auth_user_roles','INSERT')
			AND has_table_privilege($2,'nexus.auth_user_roles','DELETE')
			AND has_column_privilege($2,'nexus.auth_user_roles','role','UPDATE')
			AND NOT has_column_privilege($2,'nexus.auth_user_roles','user_id','UPDATE')
			AND has_table_privilege($2,'nexus.auth_role_reviews','SELECT')
			AND has_table_privilege($2,'nexus.auth_role_reviews','DELETE')
			AND NOT has_any_column_privilege($2,'nexus.auth_role_reviews','UPDATE,INSERT')
			AND NOT has_table_privilege($2,'nexus.auth_role_reviews','TRUNCATE')
			AND has_column_privilege($2,'nexus.auth_users','id','SELECT')
			AND NOT has_column_privilege($2,'nexus.auth_users','password_hash','SELECT')`,
		runtime, migrator).Scan(&preserved, &runtimeReadOnly, &migratorScoped)
	if err != nil {
		t.Fatal(err)
	}
	if !preserved || !runtimeReadOnly || !migratorScoped {
		t.Fatalf("preserved existing session: %t, runtime read only: %t, scoped migrator: %t",
			preserved, runtimeReadOnly, migratorScoped)
	}
}

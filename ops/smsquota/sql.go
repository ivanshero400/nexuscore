// Package smsquota shares the tenant quota migration with the offline restore tool.
package smsquota

import _ "embed"

//go:embed migration.sql
var MigrationSQL string

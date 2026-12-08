CREATE TABLE `hq_commands` (
	`id` text PRIMARY KEY NOT NULL,
	`action` text NOT NULL,
	`application_id` integer NOT NULL,
	`payload` text NOT NULL,
	`status` text NOT NULL,
	`created_at` text NOT NULL,
	`updated_at` text NOT NULL,
	`result` text
);
--> statement-breakpoint
CREATE TABLE `hq_snapshots` (
	`id` text PRIMARY KEY NOT NULL,
	`payload` text NOT NULL,
	`updated_at` text NOT NULL
);

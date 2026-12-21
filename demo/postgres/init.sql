-- Runs once, when the demo's Postgres is made (a new volume): the databases the tour's steps 11 and 12 use.
--
-- legacy: a database somebody built by hand before varTrack, with customers in it. Step 11 takes it over.
-- orders_staging and orders_production: empty, one for each environment of the rule `sql-orders`. Step 12 sends a change
-- to staging first. varTrack makes no database, so they are made here.

CREATE DATABASE legacy;
CREATE DATABASE orders_staging;
CREATE DATABASE orders_production;

\connect legacy

CREATE TABLE customers (
    id    bigint PRIMARY KEY,
    name  text NOT NULL,
    email text UNIQUE
);

INSERT INTO customers (id, name, email) VALUES
    (1, 'Ada Lovelace', 'ada@example.com'),
    (2, 'Grace Hopper', 'grace@example.com'),
    (3, 'Alan Turing', 'alan@example.com');

--
-- PostgreSQL database dump (schema only, fictional)
--
SET statement_timeout = 0;
SET client_encoding = 'UTF8';
SELECT pg_catalog.set_config('search_path', '', false);

CREATE SCHEMA rh;
ALTER SCHEMA rh OWNER TO admin;

CREATE FUNCTION rh.maj_horodatage() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  NEW.modifie_le := now();  -- ; inside a body
  RETURN NEW;
END;
$$;

CREATE TABLE rh.services (
    code_service character varying(10) NOT NULL,
    libelle text NOT NULL,
    budget_annuel numeric(12,2),
    CONSTRAINT services_budget_check CHECK ((budget_annuel >= (0)::numeric))
);

CREATE TABLE rh.agents (
    matricule integer NOT NULL,
    nom_naissance character varying(80) NOT NULL,
    date_embauche date DEFAULT CURRENT_DATE NOT NULL,
    code_service character varying(10),
    id_manager integer,
    salaire_brut double precision,
    actif boolean DEFAULT true,
    jeton uuid,
    modifie_le timestamp with time zone,
    notes jsonb
);

CREATE TABLE rh.absences (
    matricule integer NOT NULL,
    debut timestamp without time zone NOT NULL,
    nb_jours smallint NOT NULL,
    motif character(3)
);

CREATE SEQUENCE rh.agents_matricule_seq AS integer START WITH 1 INCREMENT BY 1 NO MINVALUE NO MAXVALUE CACHE 1;
ALTER SEQUENCE rh.agents_matricule_seq OWNED BY rh.agents.matricule;
ALTER TABLE ONLY rh.agents ALTER COLUMN matricule SET DEFAULT nextval('rh.agents_matricule_seq'::regclass);
COMMENT ON TABLE rh.agents IS 'Agents; données sensibles';

ALTER TABLE ONLY rh.services ADD CONSTRAINT services_pkey PRIMARY KEY (code_service);
ALTER TABLE ONLY rh.agents ADD CONSTRAINT agents_pkey PRIMARY KEY (matricule);
ALTER TABLE ONLY rh.agents ADD CONSTRAINT agents_jeton_key UNIQUE (jeton);
ALTER TABLE ONLY rh.absences ADD CONSTRAINT absences_pkey PRIMARY KEY (matricule, debut);
CREATE INDEX idx_agents_service ON rh.agents USING btree (code_service);
CREATE TRIGGER trg_maj BEFORE UPDATE ON rh.agents FOR EACH ROW EXECUTE FUNCTION rh.maj_horodatage();
ALTER TABLE ONLY rh.agents ADD CONSTRAINT agents_service_fkey FOREIGN KEY (code_service) REFERENCES rh.services(code_service);
ALTER TABLE ONLY rh.agents ADD CONSTRAINT agents_manager_fkey FOREIGN KEY (id_manager) REFERENCES rh.agents(matricule) ON DELETE SET NULL;
ALTER TABLE ONLY rh.absences ADD CONSTRAINT absences_agent_fkey FOREIGN KEY (matricule) REFERENCES rh.agents(matricule);
GRANT SELECT ON TABLE rh.agents TO lecteur;

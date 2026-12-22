INSERT INTO pilotage.ca_mensuel (mois, segment_fidelite, ca_ttc)
SELECT
    CAST(DATE_TRUNC('month', co.passee_le) AS DATE) AS mois,
    COALESCE(cl.segment_fidelite, 'unknown') AS segment_fidelite,
    SUM(l.montant_ttc) AS ca_ttc
FROM boutique_prod.tbl_commandes AS co
JOIN boutique_prod.tbl_clients AS cl ON cl.id_client = co.id_client
JOIN boutique_prod.tbl_lignes AS l ON l.id_commande = co.id_commande
WHERE co.statut_commande <> 'ANNULEE'
GROUP BY 1, 2;

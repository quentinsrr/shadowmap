-- CA TTC mensuel par segment de fidelite (hors commandes annulees)
WITH commandes_valides AS (
    SELECT c.id_commande, c.id_client, DATE_TRUNC('month', c.passee_le) AS mois
    FROM boutique_prod.tbl_commandes AS c
    WHERE c.statut_commande <> 'ANNULEE'
),
montants AS (
    SELECT id_commande, SUM(montant_ttc) AS montant_ttc
    FROM boutique_prod.tbl_lignes
    GROUP BY id_commande
)
SELECT
    v.mois,
    COALESCE(cl.segment_fidelite, 'unknown') AS segment_fidelite,
    COUNT(DISTINCT v.id_commande) AS order_count,
    SUM(m.montant_ttc) AS ca_ttc
FROM commandes_valides AS v
JOIN montants AS m ON m.id_commande = v.id_commande
LEFT JOIN boutique_prod.tbl_clients AS cl ON cl.id_client = v.id_client
GROUP BY v.mois, COALESCE(cl.segment_fidelite, 'unknown')
ORDER BY v.mois, ca_ttc DESC;

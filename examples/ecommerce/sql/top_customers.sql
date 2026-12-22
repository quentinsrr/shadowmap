SELECT
    cl.courriel,
    CASE cl.segment_fidelite WHEN 'PLATINE' THEN 1 ELSE 0 END AS est_vip,
    SUM(l.montant_ttc) AS total,
    RANK() OVER (ORDER BY SUM(l.montant_ttc) DESC) AS rang
FROM boutique_prod.tbl_clients AS cl
JOIN boutique_prod.tbl_commandes AS co ON co.id_client = cl.id_client
JOIN boutique_prod.tbl_lignes AS l ON l.id_commande = co.id_commande
WHERE co.statut_commande IN ('EXPEDIEE', 'EN_PREPARATION')
  AND EXISTS (
      SELECT 1
      FROM boutique_prod.tbl_clients AS filleul
      WHERE filleul.id_parrain = cl.id_client
  )
GROUP BY cl.courriel, cl.segment_fidelite
HAVING SUM(l.montant_ttc) > 100
ORDER BY total DESC
LIMIT 20;

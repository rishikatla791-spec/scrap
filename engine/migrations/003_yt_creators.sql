-- Which search found a video, the creator's links to other platforms (taken from the public
-- video description), and a one-row-per-creator view for the sheet.
ALTER TABLE yt_videos ADD COLUMN found_via TEXT;
ALTER TABLE yt_videos ADD COLUMN linkedin TEXT;
ALTER TABLE yt_videos ADD COLUMN twitter TEXT;
ALTER TABLE yt_videos ADD COLUMN reddit TEXT;
ALTER TABLE yt_videos ADD COLUMN instagram TEXT;
ALTER TABLE yt_videos ADD COLUMN github TEXT;

CREATE VIEW yt_creators AS
SELECT min(v.id)                          AS id,
       v.channel_url                      AS channel_url,
       max(v.channel)                     AS channel,
       max(v.subscribers)                 AS subscribers,
       count(*)                           AS videos_found,
       sum(coalesce(v.views, 0))          AS total_views,
       group_concat(DISTINCT v.language)  AS languages,
       group_concat(DISTINCT v.found_via) AS found_via,
       group_concat(DISTINCT v.linkedin)  AS linkedin,
       group_concat(DISTINCT v.twitter)   AS twitter,
       group_concat(DISTINCT v.reddit)    AS reddit,
       group_concat(DISTINCT v.instagram) AS instagram,
       group_concat(DISTINCT v.github)    AS github,
       (SELECT t.title FROM yt_videos t WHERE t.channel_url = v.channel_url ORDER BY t.views DESC LIMIT 1) AS top_video_title,
       (SELECT t.url   FROM yt_videos t WHERE t.channel_url = v.channel_url ORDER BY t.views DESC LIMIT 1) AS top_video_url,
       min(v.first_seen)                  AS first_seen,
       max(v.last_seen)                   AS last_seen
FROM yt_videos v
WHERE v.channel_url IS NOT NULL
GROUP BY v.channel_url;

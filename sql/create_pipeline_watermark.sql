IF OBJECT_ID(N'[dbo].[pipeline_watermark]', N'U') IS NULL
BEGIN
    CREATE TABLE [dbo].[pipeline_watermark] (
        table_name sysname NOT NULL CONSTRAINT PK_pipeline_watermark PRIMARY KEY,
        source_view sysname NOT NULL,
        target_table sysname NOT NULL,
        cursor_column sysname NOT NULL,
        cursor_type varchar(30) NOT NULL,
        watermark_value nvarchar(100) NULL,
        last_success_utc datetime2(7) NULL,
        last_row_count bigint NOT NULL CONSTRAINT DF_pipeline_watermark_last_row_count DEFAULT (0),
        last_run_id uniqueidentifier NULL,
        updated_at_utc datetime2(7) NOT NULL CONSTRAINT DF_pipeline_watermark_updated_at DEFAULT SYSUTCDATETIME()
    );
END;

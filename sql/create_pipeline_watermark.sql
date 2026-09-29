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

MERGE [dbo].[pipeline_watermark] AS tgt
USING (
    VALUES
        (
            N'Medhub_users_students',
            N'vw_users_students',
            N'Medhub_users_students',
            N'studentId',
            'int',
            N'0'
        ),
        (
            N'Medhub_users_students_enrollment',
            N'vw_users_students_enrollment',
            N'Medhub_users_students_enrollment',
            N'enrollmentID',
            'int',
            N'0'
        )
) AS src (
    table_name,
    source_view,
    target_table,
    cursor_column,
    cursor_type,
    watermark_value
)
ON tgt.table_name = src.table_name
WHEN MATCHED THEN UPDATE SET
    source_view = src.source_view,
    target_table = src.target_table,
    cursor_column = src.cursor_column,
    cursor_type = src.cursor_type
WHEN NOT MATCHED THEN INSERT (
    table_name,
    source_view,
    target_table,
    cursor_column,
    cursor_type,
    watermark_value
) VALUES (
    src.table_name,
    src.source_view,
    src.target_table,
    src.cursor_column,
    src.cursor_type,
    src.watermark_value
);
